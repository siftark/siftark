"""User-level local configuration (``~/Library/Application Support/Siftark/config.json``).

Stdlib-only so every layer can resolve neutral defaults and user overrides
without importing service orchestration or GUI modules.

Resolution priority for ``library_root``:
  explicit argument > ``SIFTARK_LIBRARY_ROOT`` > ``CLIP_LIBRARY_ROOT`` (legacy)
  > ``config.json["library_root"]`` > ``~/Documents/Siftark Library``
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "APP_SUPPORT_DIR",
    "BACKUP_ROOT_ENV",
    "CLIP_LIBRARY_ROOT_ENV",
    "CONFIG_PATH_ENV",
    "DEFAULT_BACKUP_ROOT",
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_EXTENSION_ID",
    "DEFAULT_LIBRARY_ROOT",
    "DEFAULT_SECRETS_DIR",
    "EXTENSION_ID_ENV",
    "SECRETS_DIR_ENV",
    "SIFTARK_LIBRARY_ROOT_ENV",
    "UserConfig",
    "config_file_path",
    "is_valid_extension_id",
    "load_raw_config",
    "load_user_config",
    "save_user_config",
]

APP_SUPPORT_DIR = Path("~/Library/Application Support/Siftark")
DEFAULT_CONFIG_PATH = APP_SUPPORT_DIR / "config.json"
DEFAULT_LIBRARY_ROOT = Path("~/Documents/Siftark Library")
DEFAULT_BACKUP_ROOT = Path("~/Documents/Siftark Backups")
DEFAULT_SECRETS_DIR = APP_SUPPORT_DIR / "secrets"
DEFAULT_EXTENSION_ID = "lelolfnjjhaojeebbomcagliehhmninm"

CONFIG_PATH_ENV = "SIFTARK_CONFIG_PATH"
SIFTARK_LIBRARY_ROOT_ENV = "SIFTARK_LIBRARY_ROOT"
CLIP_LIBRARY_ROOT_ENV = "CLIP_LIBRARY_ROOT"
BACKUP_ROOT_ENV = "SIFTARK_BACKUP_ROOT"
SECRETS_DIR_ENV = "SIFTARK_SECRETS_DIR"
EXTENSION_ID_ENV = "SIFTARK_EXTENSION_ID"

_EXTENSION_ID_RE = re.compile(r"^[a-p]{32}$")
_MAX_CONFIG_BYTES = 262_144


def is_valid_extension_id(value: str | None) -> bool:
    return bool(isinstance(value, str) and _EXTENSION_ID_RE.fullmatch(value.strip()))


def config_file_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path).expanduser()
    env_path = os.environ.get(CONFIG_PATH_ENV, "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return DEFAULT_CONFIG_PATH.expanduser()


def _load_existing_for_save(cfg_path: Path) -> dict[str, Any]:
    """Read existing config.json strictly before save.

    Returns ``{}`` ONLY when ``cfg_path`` does not exist (``FileNotFoundError``).
    Any unreadable, oversized, symlinked, non-regular, or malformed existing file
    raises ``ValueError`` so ``save_user_config`` never silently wipes user/plugin keys.
    """
    if cfg_path.parent.is_symlink():
        raise ValueError("Refusing to write config through a symlink")
    try:
        st = cfg_path.lstat()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ValueError(f"Refusing to overwrite unreadable config file: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise ValueError("Refusing to write config through a symlink")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("Refusing to overwrite non-regular config path")
    if st.st_size > _MAX_CONFIG_BYTES:
        raise ValueError(f"Refusing to overwrite config larger than {_MAX_CONFIG_BYTES} bytes")
    try:
        raw_text = cfg_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"Refusing to overwrite unreadable config file: {exc}") from exc
    try:
        parsed = json.loads(raw_text)
    except ValueError as exc:
        raise ValueError(f"Refusing to overwrite malformed config JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Refusing to overwrite non-object config JSON")
    return dict(parsed)


def load_raw_config(path: str | Path | None = None) -> dict[str, Any]:
    """Read raw config.json dict (preserving custom/plugin keys). Returns {} if absent/invalid."""
    cfg_path = config_file_path(path)
    try:
        if cfg_path.is_symlink() or cfg_path.parent.is_symlink():
            return {}
        if not cfg_path.is_file() or cfg_path.stat().st_size > _MAX_CONFIG_BYTES:
            return {}
        parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def _clean_path_str(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


@dataclass(frozen=True, slots=True)
class UserConfig:
    """Resolved user configuration values (paths expanded, unknown keys left intact on disk)."""

    library_root: Path
    backup_root: Path
    secrets_dir: Path
    extension_id: str
    config_path: Path


def load_user_config(path: str | Path | None = None) -> UserConfig:
    """Resolve user config with env overrides > config.json > neutral OSS defaults."""
    cfg_path = config_file_path(path)
    raw = load_raw_config(cfg_path)

    lib_raw = (
        _clean_path_str(os.environ.get(SIFTARK_LIBRARY_ROOT_ENV))
        or _clean_path_str(os.environ.get(CLIP_LIBRARY_ROOT_ENV))
        or _clean_path_str(raw.get("library_root"))
        or str(DEFAULT_LIBRARY_ROOT)
    )
    backup_raw = (
        _clean_path_str(os.environ.get(BACKUP_ROOT_ENV))
        or _clean_path_str(raw.get("backup_root"))
        or str(DEFAULT_BACKUP_ROOT)
    )
    secrets_raw = (
        _clean_path_str(os.environ.get(SECRETS_DIR_ENV))
        or _clean_path_str(raw.get("secrets_dir"))
        or str(DEFAULT_SECRETS_DIR)
    )
    env_ext = _clean_path_str(os.environ.get(EXTENSION_ID_ENV))
    cfg_ext = _clean_path_str(raw.get("extension_id"))
    if is_valid_extension_id(env_ext):
        extension_id = str(env_ext)
    elif is_valid_extension_id(cfg_ext):
        extension_id = str(cfg_ext)
    else:
        extension_id = DEFAULT_EXTENSION_ID

    return UserConfig(
        library_root=Path(lib_raw).expanduser(),
        backup_root=Path(backup_raw).expanduser(),
        secrets_dir=Path(secrets_raw).expanduser(),
        extension_id=extension_id,
        config_path=cfg_path,
    )


def save_user_config(updates: Mapping[str, Any], path: str | Path | None = None) -> Path:
    """Atomically merge ``updates`` into config.json, preserving unknown keys (e.g. plugin keys)."""
    cfg_path = config_file_path(path)
    existing = _load_existing_for_save(cfg_path)
    for key, value in updates.items():
        if value is None:
            existing.pop(key, None)
        else:
            existing[key] = value
    cfg_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=cfg_path.parent, prefix=".config-", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(existing, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, cfg_path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return cfg_path
