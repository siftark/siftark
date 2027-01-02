"""Unit tests for stdlib-only ``siftark.i18n``."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from siftark import i18n
from siftark.i18n import (
    DEFAULT_LOCALE,
    current_locale,
    normalize_locale,
    resolve_localized,
    t,
    tr,
    use_locale,
)


def test_i18n_module_has_zero_internal_siftark_imports() -> None:
    source = Path(i18n.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("siftark"), alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("siftark"), node.module


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "zh-CN"),
        ("", "zh-CN"),
        ("   ", "zh-CN"),
        ("zh", "zh-CN"),
        ("zh-CN", "zh-CN"),
        ("zh_CN.UTF-8", "zh-CN"),
        ("zh-Hant", "zh-CN"),
        ("en", "en-US"),
        ("en-US", "en-US"),
        ("en_GB.UTF-8", "en-US"),
        ("EN_us@euro", "en-US"),
        ("english", "en-US"),
        ("fr-FR", "zh-CN"),
        ("unknown", "zh-CN"),
    ],
)
def test_normalize_locale(raw: str | None, expected: str) -> None:
    assert normalize_locale(raw) == expected


def test_context_var_use_locale_nesting_and_exception_cleanup() -> None:
    assert DEFAULT_LOCALE == "zh-CN"
    assert current_locale() == "zh-CN"
    assert tr("中文", "English") == "中文"

    with use_locale("en_GB") as active:
        assert active == "en-US"
        assert current_locale() == "en-US"
        assert tr("中文", "English") == "English"
        assert t(None, "中文", "English") == "English"
        assert t("zh-CN", "中文", "English") == "中文"

        with use_locale("zh") as inner:
            assert inner == "zh-CN"
            assert tr("中文", "English") == "中文"

        assert current_locale() == "en-US"
        with pytest.raises(RuntimeError), use_locale("zh-CN"):
            assert current_locale() == "zh-CN"
            raise RuntimeError("boom")
        assert current_locale() == "en-US"

    assert current_locale() == "zh-CN"


def test_resolve_localized_lookup_and_fallbacks() -> None:
    labels = {"zh-CN": "同步", "en-US": "Sync"}
    assert resolve_localized(labels, "Fallback", "zh-CN") == "同步"
    assert resolve_localized(labels, "Fallback", "en-US") == "Sync"
    assert resolve_localized({"en": "Short EN"}, "默认", "en-US") == "Short EN"
    assert resolve_localized({"en_GB": "British"}, "默认", "en-US") == "British"
    assert resolve_localized({"zh_TW": "繁體"}, "Default", "zh-CN") == "繁體"
    assert resolve_localized({"fr-FR": "Synchroniser"}, "默认", "zh-CN") == "默认"
    assert resolve_localized({"en-US": "   "}, "Fallback", "en-US") == "Fallback"
    assert resolve_localized(None, "Fallback", "en-US") == "Fallback"

    with use_locale("en-US"):
        assert resolve_localized(labels, "Fallback") == "Sync"
