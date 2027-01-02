"""OS-aware default path resolvers for Siftark (stdlib-only, zero internal imports).

All resolvers evaluate ``sys.platform`` and XDG environment variables at call
time so tests and multi-platform hosts see live behavior without reload hacks.

- **macOS (``darwin``)**: preserves exact v0.1.x paths under
  ``~/Library/Application Support/Siftark`` and ``~/Documents``.
- **Linux / non-darwin POSIX**: follows XDG Base Directory Specification:
  - Config & secrets: ``${XDG_CONFIG_HOME:-~/.config}/siftark/{config.json,secrets}``
  - Data (library / backups / sample):
    ``${XDG_DATA_HOME:-~/.local/share}/siftark/{library,backups,sample}``
  - Cache (embeddings model):
    ``${XDG_CACHE_HOME:-~/.cache}/siftark/models/qwen3-embedding-0.6b``
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

__all__ = [
    "MACOS_APP_SUPPORT_DIR",
    "MACOS_BACKUP_ROOT",
    "MACOS_CONFIG_PATH",
    "MACOS_EMBEDDING_CACHE_DIR",
    "MACOS_LIBRARY_ROOT",
    "MACOS_SAMPLE_ROOT",
    "MACOS_SECRETS_DIR",
    "app_cache_dir",
    "app_config_dir",
    "app_data_dir",
    "claude_desktop_config_hint",
    "default_backup_root",
    "default_config_path",
    "default_embedding_cache_dir",
    "default_library_root",
    "default_sample_root",
    "default_secrets_dir",
]

MACOS_APP_SUPPORT_DIR = Path("~/Library/Application Support/Siftark")
MACOS_CONFIG_PATH = MACOS_APP_SUPPORT_DIR / "config.json"
MACOS_SECRETS_DIR = MACOS_APP_SUPPORT_DIR / "secrets"
MACOS_SAMPLE_ROOT = MACOS_APP_SUPPORT_DIR / "Sample Library"
MACOS_EMBEDDING_CACHE_DIR = MACOS_APP_SUPPORT_DIR / "models" / "qwen3-embedding-0.6b"
MACOS_LIBRARY_ROOT = Path("~/Documents/Siftark Library")
MACOS_BACKUP_ROOT = Path("~/Documents/Siftark Backups")


def _maybe_expand(path: Path, *, expand: bool) -> Path:
    return path.expanduser() if expand else path


def _xdg_base(env_var: str, fallback: str, *, expand: bool) -> Path:
    """Resolve an XDG base directory, ignoring empty or relative overrides per XDG spec."""
    raw = os.environ.get(env_var, "").strip()
    if raw:
        candidate = Path(raw)
        if candidate.expanduser().is_absolute():
            return _maybe_expand(candidate, expand=expand)
    return _maybe_expand(Path(fallback), expand=expand)


def app_config_dir(*, expand: bool = True) -> Path:
    if sys.platform == "darwin":
        return _maybe_expand(MACOS_APP_SUPPORT_DIR, expand=expand)
    return _xdg_base("XDG_CONFIG_HOME", "~/.config", expand=expand) / "siftark"


def app_data_dir(*, expand: bool = True) -> Path:
    if sys.platform == "darwin":
        return _maybe_expand(MACOS_APP_SUPPORT_DIR, expand=expand)
    return _xdg_base("XDG_DATA_HOME", "~/.local/share", expand=expand) / "siftark"


def app_cache_dir(*, expand: bool = True) -> Path:
    if sys.platform == "darwin":
        return _maybe_expand(MACOS_APP_SUPPORT_DIR, expand=expand)
    return _xdg_base("XDG_CACHE_HOME", "~/.cache", expand=expand) / "siftark"


def default_config_path(*, expand: bool = True) -> Path:
    if sys.platform == "darwin":
        return _maybe_expand(MACOS_CONFIG_PATH, expand=expand)
    return app_config_dir(expand=expand) / "config.json"


def default_secrets_dir(*, expand: bool = True) -> Path:
    if sys.platform == "darwin":
        return _maybe_expand(MACOS_SECRETS_DIR, expand=expand)
    return app_config_dir(expand=expand) / "secrets"


def default_library_root(*, expand: bool = True) -> Path:
    if sys.platform == "darwin":
        return _maybe_expand(MACOS_LIBRARY_ROOT, expand=expand)
    return app_data_dir(expand=expand) / "library"


def default_backup_root(*, expand: bool = True) -> Path:
    if sys.platform == "darwin":
        return _maybe_expand(MACOS_BACKUP_ROOT, expand=expand)
    return app_data_dir(expand=expand) / "backups"


def default_sample_root(*, expand: bool = True) -> Path:
    if sys.platform == "darwin":
        return _maybe_expand(MACOS_SAMPLE_ROOT, expand=expand)
    return app_data_dir(expand=expand) / "sample"


def default_embedding_cache_dir(*, expand: bool = True) -> Path:
    if sys.platform == "darwin":
        return _maybe_expand(MACOS_EMBEDDING_CACHE_DIR, expand=expand)
    return app_cache_dir(expand=expand) / "models" / "qwen3-embedding-0.6b"


def claude_desktop_config_hint() -> str:
    """Human-readable config path hint for Claude Desktop MCP setup."""
    if sys.platform == "darwin":
        return "~/Library/Application Support/Claude/claude_desktop_config.json"
    if sys.platform == "win32":
        return r"%APPDATA%\Claude\claude_desktop_config.json"
    base = _xdg_base("XDG_CONFIG_HOME", "~/.config", expand=False)
    return f"{base.as_posix()}/Claude/claude_desktop_config.json"
