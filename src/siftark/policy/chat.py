"""Persisted connection metadata and the public, credential-free run selection."""

from __future__ import annotations

import hashlib
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from siftark.policy.llm_options import LlmOptions

Wire = Literal["compatible", "reasoning", "deepseek"]
Effort = Literal["off", "low", "medium", "high", "max"]
Label = Annotated[str, Field(min_length=1, max_length=80, pattern=r"^[^\x00-\x1f\x7f]+$")]

#: Explicit loopback hosts permitted when ``allow_local_http=True``.
LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


def valid_model_id(model: str | None) -> bool:
    return bool(model and len(model) <= 256 and model.isprintable() and model == model.strip())


def is_loopback_http_url(value: str) -> bool:
    """Return True iff ``value`` is a clean plain-HTTP URL pointing strictly to loopback."""
    if (
        not isinstance(value, str)
        or not value
        or "?" in value
        or "#" in value
        or "\\" in value
        or not value.isprintable()
        or any(c.isspace() for c in value)
    ):
        return False
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        return False
    host = (url.hostname or "").lower()
    return (
        url.scheme == "http"
        and host in LOOPBACK_HOSTS
        and url.username is None
        and url.password is None
        and port != 0
    )


def endpoint(value: str, *, allow_local_http: bool = False) -> str:
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        raise ValueError("invalid provider URL") from None
    host = (url.hostname or "").lower()
    scheme_ok = url.scheme == "https" or (
        allow_local_http and url.scheme == "http" and host in LOOPBACK_HOSTS
    )
    if (
        not scheme_ok
        or not host
        or url.username is not None
        or url.password is not None
        or "?" in value
        or "#" in value
        or "\\" in value
        or not value.isprintable()
        or any(c.isspace() for c in value)
        or port == 0
    ):
        raise ValueError("invalid provider URL")
    return value.rstrip("/")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, str_strip_whitespace=True)


class ModelSpec(Strict):
    name: Label
    model: str
    context: int = Field(ge=2048, le=16_777_216)
    output: int = Field(ge=1, le=16_777_215)
    wire: Wire = "compatible"
    levels: list[Effort] = Field(default_factory=lambda: ["off"], min_length=1, max_length=5)
    tools: bool = True
    enabled: bool = True

    @model_validator(mode="after")
    def consistent(self):
        if not valid_model_id(self.model) or self.output + 1024 > self.context:
            raise ValueError("invalid model or capacity")
        if len(set(self.levels)) != len(self.levels):
            raise ValueError("duplicate level")
        if self.wire == "compatible" and self.levels != ["off"]:
            raise ValueError("plain chat has no effort field")
        if (self.wire == "deepseek" and "medium" in self.levels) or (
            self.wire == "reasoning" and "max" in self.levels
        ):
            raise ValueError("unsupported level")
        return self


class Model(ModelSpec):
    id: Label

    def options(self, base: LlmOptions) -> LlmOptions:
        answer = min(base.answer_max_tokens, self.output, self.context // 2)
        review = min(base.review_max_tokens, self.output, self.context // 2)
        return LlmOptions.model_validate(
            {
                **base.model_dump(),
                "context_window": self.context,
                "max_input_tokens": min(base.max_input_tokens, self.context - max(answer, review))
                if self.id == "original" and self.context == base.context_window
                else self.context - max(answer, review),
                "max_output_tokens": self.output,
                "display_name": self.name,
                "answer_max_tokens": answer,
                "review_max_tokens": review,
                "review_thinking": self.wire == "deepseek"
                and "low" in self.levels
                and base.review_thinking,
            }
        )


class Provider(Strict):
    id: Label
    name: Label
    url: str = Field(max_length=512)
    key_ref: str = Field(default="", repr=False)
    enabled: bool = True
    allow_local_http: bool = False
    models: list[Model] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def checked(self):
        normalized = endpoint(self.url, allow_local_http=self.allow_local_http)
        object.__setattr__(self, "url", normalized)
        return self

    @property
    def recipient(self) -> str:
        return hashlib.sha256(f"{self.id}\n{self.url}\n{self.key_ref}".encode()).hexdigest()


class ChatCatalog(Strict):
    providers: list[Provider] = Field(default_factory=list, max_length=50)
    default: str = ""
    web: bool = True
    notes: bool = True
    calc: bool = True
    limits: LlmOptions | None = None

    @model_validator(mode="after")
    def unique(self):
        ids = [m.id for p in self.providers for m in p.models]
        if (
            len(set(ids)) != len(ids)
            or self.default
            and self.default not in ids
            or len({p.id for p in self.providers}) != len(self.providers)
            or any(len({m.model for m in p.models}) != len(p.models) for p in self.providers)
        ):
            raise ValueError("duplicate or missing selection")
        return self

    def select(self, mid: str) -> tuple[Provider, Model]:
        for p in self.providers:
            for m in p.models:
                if m.id == mid:
                    return p, m
        raise ValueError("unknown selection")


class Selection(Strict):
    model: Label
    revision: str
    effort: Effort = "off"
    notes: bool = False
    calc: bool = False
    x_vault: bool = False
    confirmed: bool = False
