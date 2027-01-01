"""Typed capability registry shared by in-app Agent, desktop, JSON CLI, and MCP."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from siftark.application.capabilities.context import CallerKind, InteractionContext

ConfirmationLevel = Literal["none", "trusted_human"]


@dataclass(frozen=True)
class CapabilitySpec:
    id: str
    domain: str
    title: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    effects: tuple[str, ...]
    allowed_callers: frozenset[CallerKind]
    confirmation: ConfirmationLevel
    idempotency: str
    availability: Callable[[Any], dict[str, Any]]
    handler: Callable[[Any, InteractionContext, dict[str, Any]], dict[str, Any]]

    def describe(
        self, service: Any | None = None, *, caller: CallerKind | None = None
    ) -> dict[str, Any]:
        avail = (
            self.availability(service)
            if service is not None
            else {"status": "unknown", "reason": None}
        )
        return {
            "id": self.id,
            "domain": self.domain,
            "title": self.title,
            "description": self.description,
            "effects": list(self.effects),
            "allowed_callers": sorted(self.allowed_callers),
            "confirmation": self.confirmation,
            "idempotency": self.idempotency,
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "availability": avail,
            **({"caller_allowed": caller in self.allowed_callers} if caller is not None else {}),
        }


class CapabilityDenied(PermissionError):
    """Raised when a caller invokes a capability outside its allowed set."""


class CapabilityRegistry:
    def __init__(self, specs: list[CapabilitySpec]) -> None:
        self._specs: dict[str, CapabilitySpec] = {}
        for spec in specs:
            if spec.id in self._specs:
                raise ValueError(f"Duplicate capability id: {spec.id}")
            self._specs[spec.id] = spec

    def get(self, cap_id: str) -> CapabilitySpec:
        if cap_id not in self._specs:
            raise KeyError(f"Unknown capability: {cap_id}")
        return self._specs[cap_id]

    def list(
        self,
        *,
        caller: CallerKind | None = None,
        domain: str | None = None,
    ) -> list[CapabilitySpec]:
        items = list(self._specs.values())
        if caller is not None:
            items = [s for s in items if caller in s.allowed_callers]
        if domain is not None:
            items = [s for s in items if s.domain == domain]
        return items

    def describe_all(
        self,
        service: Any | None = None,
        *,
        caller: CallerKind | None = None,
        domain: str | None = None,
    ) -> list[dict[str, Any]]:
        return [
            spec.describe(service, caller=caller)
            for spec in self.list(caller=caller, domain=domain)
        ]

    def invoke(
        self,
        cap_id: str,
        service: Any,
        ctx: InteractionContext,
        args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        spec = self.get(cap_id)
        if ctx.caller not in spec.allowed_callers:
            raise CapabilityDenied(f"Caller {ctx.caller!r} is not allowed to invoke {cap_id!r}")
        return spec.handler(service, ctx, dict(args or {}))
