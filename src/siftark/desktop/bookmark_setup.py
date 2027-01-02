"""One explicit, local opt-in per browser for the next extension installation.

Only the local setup command can prepare an opt-in. An unpacked folder never
contains one. The identifier is a random delivery ID, not a login credential.
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import sys
import tempfile
import uuid
import warnings
from pathlib import Path

from siftark.plugins import BrowserClientSpec, iter_browser_clients
from siftark.service.backup import browser_write_window

Client = str
_DEFAULT_HOST_NAME = "app.siftark.clipper"
_HOST_NAME_RE = re.compile(r"^[a-z0-9_]+(?:\.[a-z0-9_]+)+$")

#: Core OSS macOS Chromium browsers (plugins extend via ``Plugin.browsers``).
CORE_BROWSERS: tuple[BrowserClientSpec, ...] = (
    BrowserClientSpec("chrome", "Chrome", "Google/Chrome", "host"),
    BrowserClientSpec("arc", "Arc", "Arc/User Data", "host"),
    BrowserClientSpec("brave", "Brave", "BraveSoftware/Brave-Browser", "host"),
    BrowserClientSpec("edge", "Edge", "Microsoft Edge", "host"),
    BrowserClientSpec("vivaldi", "Vivaldi", "Vivaldi", "host"),
    BrowserClientSpec("chromium", "Chromium", "Chromium", "host"),
)

_CORE_BROWSER_IDS: frozenset[str] = frozenset(spec.id for spec in CORE_BROWSERS)
CLIENT_NAMES: dict[str, str] = {spec.id: spec.display_name for spec in CORE_BROWSERS}

PENDING = {"v": 1, "state": "pending", "mode": "bookmark_visible", "catchUp": True}


def _has_bad_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch == "\\" for ch in value)


def _is_safe_segment(value: object) -> bool:
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    if value in (".", "..") or "/" in value or ":" in value or _has_bad_chars(value):
        return False
    return not Path(value).is_absolute()


def _is_safe_relpath(value: object) -> bool:
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    if value.startswith("/") or ":" in value or _has_bad_chars(value):
        return False
    parts = value.split("/")
    return all(part not in ("", ".", "..") for part in parts)


def is_valid_plugin_browser_spec(spec: BrowserClientSpec) -> bool:
    """Validate plugin ``BrowserClientSpec`` cannot collide with core IDs or escape paths."""
    if not _is_safe_segment(spec.id) or spec.id in _CORE_BROWSER_IDS:
        return False
    if not _is_safe_segment(spec.display_name):
        return False
    if not _is_safe_relpath(spec.app_support_relpath):
        return False
    return _is_safe_segment(spec.launcher_name)


def safe_plugin_browser_clients() -> list[BrowserClientSpec]:
    """Return validated plugin browser specs, skipping colliding or unsafe entries."""
    out: list[BrowserClientSpec] = []
    seen = set(_CORE_BROWSER_IDS)
    seen_names = {spec.display_name.strip().casefold() for spec in CORE_BROWSERS}
    for plugin_spec in iter_browser_clients():
        name_key = (
            plugin_spec.display_name.strip().casefold()
            if isinstance(plugin_spec.display_name, str)
            else ""
        )
        if (
            not is_valid_plugin_browser_spec(plugin_spec)
            or plugin_spec.id in seen
            or name_key in seen_names
        ):
            warnings.warn(
                f"Ignoring invalid or colliding plugin browser spec: {plugin_spec.id!r}",
                UserWarning,
                stacklevel=2,
            )
            continue
        seen.add(plugin_spec.id)
        seen_names.add(name_key)
        out.append(plugin_spec)
    return out


def browser_clients() -> dict[str, BrowserClientSpec]:
    """Return all registered Chromium browser specs (built-in OSS + validated plugins)."""
    specs: dict[str, BrowserClientSpec] = {spec.id: spec for spec in CORE_BROWSERS}
    for plugin_spec in safe_plugin_browser_clients():
        specs[plugin_spec.id] = plugin_spec
    return specs


def client_display_name(client: Client) -> str:
    specs = browser_clients()
    if client not in specs:
        raise ValueError(f"Unsupported browser client: {client!r}")
    name = specs[client].display_name
    if not _is_safe_segment(name):
        raise ValueError(f"Unsafe browser display name: {name!r}")
    return name


def _resolve_active_host_name(host_name: str | None = None) -> str:
    if isinstance(host_name, str) and len(host_name) <= 128 and _HOST_NAME_RE.fullmatch(host_name):
        return host_name
    exe_path = Path(sys.executable).resolve()
    if exe_path.parent.parent.name == "runtime":
        try:
            resources = exe_path.parents[2]
            info = plistlib.loads((resources.parent / "Info.plist").read_bytes())
        except (IndexError, OSError, plistlib.InvalidFileException):
            info = None
        if isinstance(info, dict):
            raw = info.get("SiftarkNativeHost")
            if isinstance(raw, str) and len(raw) <= 128 and _HOST_NAME_RE.fullmatch(raw):
                return raw
    return _DEFAULT_HOST_NAME


def _default_app_config_dir(host_name: str | None = None) -> Path:
    resolved_host = _resolve_active_host_name(host_name)
    app_dir = "Siftark" if resolved_host == _DEFAULT_HOST_NAME else resolved_host
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support" / app_dir
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "").strip()
        base = Path(appdata).expanduser() if appdata else Path.home() / "AppData/Roaming"
        return base / app_dir
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    linux_dir = "siftark" if resolved_host == _DEFAULT_HOST_NAME else resolved_host
    return base / linux_dir


def receipt_path(client: Client = "chrome", *, host_name: str | None = None) -> Path:
    support = _default_app_config_dir(host_name).resolve(strict=False)
    target = support / client_display_name(client) / "x-bookmarks-setup.json"
    resolved = target.resolve(strict=False)
    if not resolved.is_relative_to(support) or resolved.parent == support:
        raise ValueError(f"Setup path escapes support directory: {client!r}")
    return target


def _read(path: Path) -> dict:
    if path.is_symlink() or path.parent.is_symlink() or path.parent.parent.is_symlink():
        raise ValueError("Unexpected setup path")
    try:
        info = path.stat()
    except FileNotFoundError:
        return {}
    if (
        not path.is_file()
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or info.st_size > 512
    ):
        raise ValueError("Unexpected setup file")
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict) or not data:
        raise ValueError("Invalid setup state")
    return data


def status(client: Client = "chrome", *, host_name: str | None = None) -> str | None:
    """Historical installation receipt, not a live query of browser settings."""
    try:
        state = _read(receipt_path(client, host_name=host_name))
    except (ValueError, OSError):
        return "unavailable"
    if not state:
        return None
    if state == PENDING:
        return "pending"
    phase = state.get("state")
    delivery = state.get("delivery")
    if (
        phase in ("claimed", "confirmed")
        and isinstance(delivery, str)
        and state == {**PENDING, "state": phase, "delivery": delivery}
    ):
        return phase
    return "unavailable"


def _store(path: Path, data: dict) -> None:
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as output:
        scratch = Path(output.name)
        json.dump(data, output, sort_keys=True)
    try:
        os.replace(scratch, path)
    finally:
        scratch.unlink(missing_ok=True)


def prepare(client: Client = "chrome", *, host_name: str | None = None) -> None:
    """One pending request per user and browser. Never reset a claimed or confirmed request."""
    path = receipt_path(client, host_name=host_name)
    if path.parent.is_symlink() or path.parent.parent.is_symlink():
        raise ValueError("Unexpected setup directory")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with browser_write_window(path.parent, timeout=2):
        state = _read(path)
        if not state:
            _store(path, PENDING)
        elif state != PENDING:
            raise ValueError("已有安装领取了设置。请直接在扩展中调整开关。")


def exchange(packet: dict, client: Client = "chrome", *, host_name: str | None = None) -> str:
    """Only one profile can claim it. A lost reply is safe to repeat for that ID."""
    delivery = packet.get("delivery")
    if (
        set(packet) != {"v", "op", "delivery"}
        or type(packet["v"]) is not int
        or packet["v"] != 1
        or not isinstance(delivery, str)
        or str(uuid.UUID(delivery)) != delivery
        or packet["op"] not in ("claim_bookmarks", "confirm_bookmarks")
    ):
        return "blocked"
    try:
        path = receipt_path(client, host_name=host_name)
    except ValueError:
        return "blocked"
    if not path.parent.is_dir():
        return "no_setup"
    with browser_write_window(path.parent, timeout=2):
        state = _read(path)
        claimed = {**PENDING, "state": "claimed", "delivery": delivery}
        confirmed = {**claimed, "state": "confirmed"}
        if packet["op"] == "claim_bookmarks":
            if state == PENDING:
                _store(path, claimed)
            elif state != claimed:
                return "no_setup"
            return "enable_visible_bookmarks"
        if state == claimed:
            _store(path, confirmed)
        elif state != confirmed:
            return "blocked"
        return "confirmed"
