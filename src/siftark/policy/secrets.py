"""Secret reference resolution (Invariant 3): confined root, env fallback, optional Keychain.

Defaults to an app-private ``0700`` directory with ``0600`` files
(``~/Library/Application Support/Siftark/secrets/`` or ``secrets_dir`` from
``SIFTARK_SECRETS_DIR`` / ``config.json``). Secret values are only returned to
callers and never included in exception messages, logs, manifests, or exports.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from siftark.paths import (
    MACOS_SECRETS_DIR,
)
from siftark.paths import (
    default_config_path as _paths_default_config_path,
)
from siftark.paths import (
    default_secrets_dir as _paths_default_secrets_dir,
)

__all__ = [
    "ALLOWED_ENV_SECRETS",
    "DEFAULT_SECRETS_DIR",
    "KEYCHAIN_SERVICE",
    "KeychainBackend",
    "MacOSKeychainBackend",
    "SecretRefError",
    "default_secrets_dir",
    "read_secret",
    "resolve_env_secret",
    "secret_is_available",
    "write_secret",
]

DEFAULT_SECRETS_DIR = MACOS_SECRETS_DIR
KEYCHAIN_SERVICE = "app.siftark.desktop"

ALLOWED_ENV_SECRETS: frozenset[str] = frozenset(
    {
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "ANTHROPIC_API_KEY",
        "TAVILY_API_KEY",
        "BRAVE_API_KEY",
        "SIFTARK_SEARCH_API_KEY",
        "SIFTARK_ASR_API_KEY",
    }
)

_SAFE_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


class SecretRefError(Exception):
    """Invalid, escaped, or unreadable secret reference. Message never includes secret content."""


class KeychainBackend(Protocol):
    """Injectable protocol for optional macOS Keychain secret storage (mockable in tests)."""

    def get(self, service: str, account: str) -> str | None: ...

    def set(self, service: str, account: str, secret: str) -> None: ...

    def delete(self, service: str, account: str) -> bool: ...


def _quote_security_arg(value: str) -> str:
    """Quote an argument for ``/usr/bin/security -i`` batch mode without shell expansion."""
    if not value or any(ch in value for ch in ("\n", "\r", "\x00")):
        raise SecretRefError("invalid keychain argument")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


class MacOSKeychainBackend:
    """Optional macOS Keychain wrapper via ``/usr/bin/security`` (explicit use only)."""

    def _check_darwin(self) -> None:
        if sys.platform != "darwin":
            raise SecretRefError("macOS Keychain is only supported on darwin")

    def exists(self, service: str, account: str) -> bool:
        """Check whether a generic password entry exists without reading its value."""
        if sys.platform != "darwin":
            return False
        proc = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", service, "-a", account],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        return proc.returncode == 0

    def get(self, service: str, account: str) -> str | None:
        self._check_darwin()
        proc = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if proc.returncode != 0:
            return None
        value = proc.stdout.strip()
        return value or None

    def set(self, service: str, account: str, secret: str) -> None:
        self._check_darwin()
        if not secret or any(ch in secret for ch in ("\n", "\r", "\x00")):
            raise SecretRefError("invalid keychain secret value")
        # Pass the secret strictly via stdin using ``security -i`` + ``-X <hex>`` so
        # neither plaintext nor encoded secret material ever appears in process argv.
        secret_hex = secret.encode("utf-8").hex()
        command = (
            f"add-generic-password -U -s {_quote_security_arg(service)}"
            f" -a {_quote_security_arg(account)} -X {secret_hex}\n"
        )
        proc = subprocess.run(
            ["/usr/bin/security", "-i"],
            input=command,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if proc.returncode != 0:
            raise SecretRefError("failed to store secret in Keychain")

    def delete(self, service: str, account: str) -> bool:
        self._check_darwin()
        proc = subprocess.run(
            ["/usr/bin/security", "delete-generic-password", "-s", service, "-a", account],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        return proc.returncode == 0


def default_secrets_dir() -> Path:
    """Resolve active secrets directory: SIFTARK_SECRETS_DIR > config.json > OS default."""
    env_dir = os.environ.get("SIFTARK_SECRETS_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    cfg_env = os.environ.get("SIFTARK_CONFIG_PATH", "").strip()
    cfg_path = Path(cfg_env).expanduser() if cfg_env else _paths_default_config_path()
    try:
        if not cfg_path.is_symlink() and not cfg_path.parent.is_symlink() and cfg_path.is_file():
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                configured = raw.get("secrets_dir")
                if isinstance(configured, str) and configured.strip():
                    return Path(configured.strip()).expanduser()
    except (OSError, ValueError):
        pass
    return _paths_default_secrets_dir()


def resolve_env_secret(names: Sequence[str] | str) -> str | None:
    """Return the first non-empty allowed environment variable secret, or None."""
    candidates = (names,) if isinstance(names, str) else tuple(names)
    for name in candidates:
        if name not in ALLOWED_ENV_SECRETS:
            continue
        val = os.environ.get(name, "").strip()
        if val:
            return val
    return None


def _read_env_ref(key_ref: str) -> str:
    var_name = key_ref[4:].strip()
    if var_name not in ALLOWED_ENV_SECRETS:
        raise SecretRefError("environment secret name is not in the allowed list")
    value = os.environ.get(var_name, "").strip()
    if not value:
        raise SecretRefError("environment secret is not set")
    return value


def _read_keychain_ref(key_ref: str, keychain: KeychainBackend | None) -> str:
    account = key_ref[9:].strip()
    if not _SAFE_ACCOUNT_RE.fullmatch(account):
        raise SecretRefError("invalid keychain account reference")
    backend = keychain if keychain is not None else MacOSKeychainBackend()
    try:
        value = backend.get(KEYCHAIN_SERVICE, account)
    except SecretRefError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise SecretRefError(f"keychain lookup failed (type={type(exc).__name__})") from exc
    if not value or not value.strip():
        raise SecretRefError("keychain secret not found")
    return value.strip()


def read_secret(
    key_ref: str,
    secrets_dir: str | Path | None = None,
    *,
    keychain: KeychainBackend | None = None,
) -> str:
    """Read a secret from a confined file path, ``env:<VAR>``, or ``keychain:<account>``."""
    if not isinstance(key_ref, str) or not key_ref.strip():
        raise SecretRefError("secret ref must be a non-empty string")
    stripped = key_ref.strip()
    if stripped.startswith("env:"):
        return _read_env_ref(stripped)
    if stripped.startswith("keychain:"):
        return _read_keychain_ref(stripped, keychain)

    root = Path(secrets_dir).expanduser() if secrets_dir is not None else default_secrets_dir()
    ref = Path(stripped).expanduser()
    if not ref.is_absolute():
        raise SecretRefError("secret ref must be an absolute path under the secrets dir")
    resolved_ref = ref.resolve()
    resolved_root = root.resolve()
    if not resolved_ref.is_relative_to(resolved_root):
        raise SecretRefError("secret ref escapes secrets dir")
    try:
        content = resolved_ref.read_text(encoding="utf-8")
    except OSError as exc:
        raise SecretRefError(f"secret file unreadable (type={type(exc).__name__})") from exc
    return content.strip()


def secret_is_available(
    key_ref: str | None,
    *,
    secrets_dir: str | Path | None = None,
    keychain: KeychainBackend | None = None,
) -> bool:
    """Check whether a secret reference can be resolved without returning its value."""
    if not isinstance(key_ref, str) or not key_ref.strip():
        return False
    stripped = key_ref.strip()
    if stripped.startswith("env:"):
        var_name = stripped[4:].strip()
        return var_name in ALLOWED_ENV_SECRETS and bool(os.environ.get(var_name, "").strip())
    if stripped.startswith("keychain:"):
        account = stripped[9:].strip()
        if not _SAFE_ACCOUNT_RE.fullmatch(account):
            return False
        if keychain is not None:
            try:
                return bool(keychain.get(KEYCHAIN_SERVICE, account))
            except Exception:  # noqa: BLE001
                return False
        try:
            return MacOSKeychainBackend().exists(KEYCHAIN_SERVICE, account)
        except Exception:  # noqa: BLE001
            return False
    root = Path(secrets_dir).expanduser() if secrets_dir is not None else default_secrets_dir()
    ref = Path(stripped).expanduser()
    if not ref.is_absolute():
        return False
    try:
        resolved_ref = ref.resolve()
        resolved_root = root.resolve()
    except OSError:
        return False
    if not resolved_ref.is_relative_to(resolved_root):
        return False
    return resolved_ref.is_file()


def write_secret(
    name: str,
    value: str,
    *,
    secrets_dir: str | Path | None = None,
) -> Path:
    """Atomically store a secret under the confined secrets dir with ``0600`` permissions."""
    if not _SAFE_FILENAME_RE.fullmatch(name) or name in (".", ".."):
        raise SecretRefError("invalid secret filename")
    raw = value.strip()
    if not raw or not raw.isascii() or not raw.isprintable() or len(raw) > 4096:
        raise SecretRefError("invalid secret value")
    root = Path(secrets_dir).expanduser() if secrets_dir is not None else default_secrets_dir()
    if root.is_symlink():
        raise SecretRefError("secrets dir must not be a symlink")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = root / name
    if target.is_symlink():
        raise SecretRefError("secret target must not be a symlink")
    fd, tmp_name = tempfile.mkstemp(dir=root, prefix=".secret-", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target
