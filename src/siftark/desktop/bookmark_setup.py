"""One explicit, local opt-in per browser for the next extension installation.

Only the local setup command can prepare an opt-in. An unpacked folder never
contains one. The identifier is a random delivery ID, not a login credential.
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from pathlib import Path

from siftark.plugins import BrowserClientSpec, iter_browser_clients
from siftark.service.backup import browser_write_window

Client = str

#: Core OSS macOS Chromium browsers (plugins extend via ``Plugin.browsers``).
CORE_BROWSERS: tuple[BrowserClientSpec, ...] = (
    BrowserClientSpec("chrome", "Chrome", "Google/Chrome", "host"),
    BrowserClientSpec("arc", "Arc", "Arc/User Data", "host"),
    BrowserClientSpec("brave", "Brave", "BraveSoftware/Brave-Browser", "host"),
    BrowserClientSpec("edge", "Edge", "Microsoft Edge", "host"),
    BrowserClientSpec("vivaldi", "Vivaldi", "Vivaldi", "host"),
    BrowserClientSpec("chromium", "Chromium", "Chromium", "host"),
)

CLIENT_NAMES: dict[str, str] = {spec.id: spec.display_name for spec in CORE_BROWSERS}

PENDING = {"v": 1, "state": "pending", "mode": "bookmark_visible", "catchUp": True}


def browser_clients() -> dict[str, BrowserClientSpec]:
    """Return all registered Chromium browser specs (built-in OSS + installed plugins)."""
    specs: dict[str, BrowserClientSpec] = {spec.id: spec for spec in CORE_BROWSERS}
    for plugin_spec in iter_browser_clients():
        specs[plugin_spec.id] = plugin_spec
    return specs


def client_display_name(client: Client) -> str:
    specs = browser_clients()
    if client not in specs:
        raise ValueError(f"Unsupported browser client: {client!r}")
    return specs[client].display_name


def receipt_path(client: Client = "chrome") -> Path:
    support = Path.home() / "Library/Application Support/Siftark"
    return support / client_display_name(client) / "x-bookmarks-setup.json"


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


def status(client: Client = "chrome") -> str | None:
    """Historical installation receipt, not a live query of browser settings."""
    try:
        state = _read(receipt_path(client))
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


def prepare(client: Client = "chrome") -> None:
    """One pending request per user and browser. Never reset a claimed or confirmed request."""
    path = receipt_path(client)
    if path.parent.is_symlink() or path.parent.parent.is_symlink():
        raise ValueError("Unexpected setup directory")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with browser_write_window(path.parent, timeout=2):
        state = _read(path)
        if not state:
            _store(path, PENDING)
        elif state != PENDING:
            raise ValueError("已有安装领取了设置。请直接在扩展中调整开关。")


def exchange(packet: dict, client: Client = "chrome") -> str:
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
        path = receipt_path(client)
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
