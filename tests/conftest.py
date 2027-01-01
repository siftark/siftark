"""Global pytest fixtures: process launch guard and strict tmp_path isolation.

Tests NEVER read or scan the host ``~/.secrets`` directory or the user's live
``~/Library/Application Support/Siftark/config.json``. Every test runs with
isolated ``SIFTARK_CONFIG_PATH``, ``SIFTARK_SECRETS_DIR``, and clean plugin state.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

import _background_guard
from siftark.plugins import reset_plugins

_CLEARED_ENV_VARS = (
    "SIFTARK_LIBRARY_ROOT",
    "CLIP_LIBRARY_ROOT",
    "SIFTARK_BACKUP_ROOT",
    "SIFTARK_EXTENSION_ID",
    "SIFTARK_SEARCH_PROVIDER",
    "SIFTARK_SEARCH_API_KEY",
    "SIFTARK_SEARXNG_URL",
    "TAVILY_API_KEY",
    "BRAVE_API_KEY",
)


def pytest_configure(config):
    # Include collection and teardown. Leave embedded pytest callers unaffected on exit.
    active = True

    def audit(event, args):
        if active:
            _background_guard.check_launch(event, args)

    def disable():
        nonlocal active
        active = False

    sys.addaudithook(audit)
    config.add_cleanup(disable)


@pytest.fixture(autouse=True)
def _isolate_user_env_and_plugins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate config, secrets dir, search/library env vars, and plugins per test."""
    env_dir = tmp_path / "_siftark_isolated"
    monkeypatch.setenv("SIFTARK_CONFIG_PATH", str(env_dir / "config.json"))
    monkeypatch.setenv("SIFTARK_SECRETS_DIR", str(env_dir / "secrets"))
    for var in _CLEARED_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    reset_plugins()
    try:
        yield
    finally:
        reset_plugins()
