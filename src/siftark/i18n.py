"""Minimal stdlib-only UI localization primitives for Siftark (zero internal imports)."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal

__all__ = [
    "DEFAULT_LOCALE",
    "SUPPORTED_LOCALES",
    "UiLocale",
    "current_locale",
    "normalize_locale",
    "resolve_localized",
    "t",
    "tr",
    "use_locale",
]

UiLocale = Literal["zh-CN", "en-US"]
DEFAULT_LOCALE: UiLocale = "zh-CN"
SUPPORTED_LOCALES: tuple[UiLocale, ...] = ("zh-CN", "en-US")

_LOCALE_VAR: ContextVar[UiLocale] = ContextVar("siftark_ui_locale", default=DEFAULT_LOCALE)


def _clean_tag(raw: str) -> str:
    return raw.strip().replace("_", "-").split(".", 1)[0].split("@", 1)[0].lower()


def normalize_locale(raw: str | None) -> UiLocale:
    """Normalize arbitrary locale tags (e.g. ``en``, ``en_US.UTF-8``, ``zh-Hans``) to UiLocale."""
    if not isinstance(raw, str) or not raw.strip():
        return DEFAULT_LOCALE
    tag = _clean_tag(raw)
    if tag in ("en", "english") or tag.startswith("en-"):
        return "en-US"
    if tag in ("zh", "chinese") or tag.startswith("zh-"):
        return "zh-CN"
    return DEFAULT_LOCALE


def current_locale() -> UiLocale:
    """Return the active locale from the current execution context."""
    return _LOCALE_VAR.get()


@contextmanager
def use_locale(locale: str | None) -> Iterator[UiLocale]:
    """Temporarily bind the active UI locale for the current context."""
    normalized = normalize_locale(locale)
    token = _LOCALE_VAR.set(normalized)
    try:
        yield normalized
    finally:
        _LOCALE_VAR.reset(token)


def t(locale: str | None, zh: str, en: str) -> str:
    """Select localized copy for ``locale`` (falling back to active context when ``None``)."""
    effective = current_locale() if locale is None else normalize_locale(locale)
    return en if effective == "en-US" else zh


def tr(zh: str, en: str) -> str:
    """Select localized copy using the current ``ContextVar`` locale."""
    return t(current_locale(), zh, en)


def resolve_localized(
    labels: Mapping[str, str] | None,
    fallback: str,
    locale: str | None = None,
) -> str:
    """Resolve a label from a ``{locale: text}`` mapping, falling back cleanly."""
    effective = current_locale() if locale is None else normalize_locale(locale)
    prefix = "en" if effective == "en-US" else "zh"
    if labels:
        exact = labels.get(effective)
        if isinstance(exact, str) and exact.strip():
            return exact
        short = labels.get(prefix)
        if isinstance(short, str) and short.strip():
            return short
        for key, value in labels.items():
            if not isinstance(key, str) or not isinstance(value, str) or not value.strip():
                continue
            tag = _clean_tag(key)
            if tag == prefix or tag.startswith(f"{prefix}-"):
                return value
    return fallback
