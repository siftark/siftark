"""One Chromium Native Messaging packet per process. No listener or GUI imports."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import plistlib
import re
import sqlite3
import struct
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, BinaryIO

from siftark.catalog import MIGRATIONS, current_version
from siftark.desktop.bookmark_setup import Client, exchange
from siftark.identity import IdentityError
from siftark.policy import PolicyLoadError, load_policy
from siftark.service.backup import BackupWindowTimeout
from siftark.service.config import LibraryConfig, default_config
from siftark.service.user_config import DEFAULT_EXTENSION_ID, load_user_config

HOST_NAME = "app.siftark.clipper"
ORIGIN = f"chrome-extension://{DEFAULT_EXTENSION_ID}/"
HEADER = struct.Struct("=I")
MAX_PACKET = 768 * 1024

# Chromium Native Messaging host names allow lowercase ASCII, digits, underscores, and dots.
_HOST_NAME_RE = re.compile(r"^[a-z0-9_]+(?:\.[a-z0-9_]+)+$")


def is_valid_host_name(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 128 and bool(_HOST_NAME_RE.fullmatch(value))


def running_bundle_plist(executable: str | Path | None = None) -> dict[str, Any] | None:
    """Read Info.plist when running from a bundled macOS ``.app/Contents/Resources/runtime``."""
    exe_path = Path(sys.executable if executable is None else executable).resolve()
    if exe_path.parent.parent.name != "runtime":
        return None
    try:
        resources = exe_path.parents[2]
        data = plistlib.loads((resources.parent / "Info.plist").read_bytes())
    except (IndexError, OSError, plistlib.InvalidFileException):
        return None
    return data if isinstance(data, dict) else None


def active_host_name(info: Mapping[str, Any] | None = None) -> str:
    """Resolve Native Messaging host name from the running bundle's ``SiftarkNativeHost``."""
    bundle_info = running_bundle_plist() if info is None else info
    if isinstance(bundle_info, Mapping):
        raw = bundle_info.get("SiftarkNativeHost")
        if is_valid_host_name(raw):
            return str(raw)
    return HOST_NAME


def active_origin() -> str:
    """Resolve the active Chromium extension origin from SIFTARK_EXTENSION_ID / config.json."""
    return f"chrome-extension://{load_user_config().extension_id}/"


def _handle(payload: bytes, cfg: LibraryConfig, client: Client) -> str:
    from siftark.service.browser_clips import Clip, save_clip, save_rich_x_clip
    from siftark.service.browser_pages import save_rich_page_clip
    from siftark.service.browser_records import RichPageClip, RichXClip

    try:
        request = json.loads(payload.decode("utf-8"))
        if request == {"v": 1, "op": "capabilities"}:
            return "v2"
        if request == {"v": 1, "op": "capabilities", "target": "v3"}:
            return "v3"
        if request == {"v": 1, "op": "capabilities", "target": "v3_social"}:
            return "v3_social"
        ping = request == {"v": 1, "op": "ping"}
        setup = isinstance(request, dict) and request.get("op") in (
            "claim_bookmarks", "confirm_bookmarks"
        )
        version = request.get("v") if isinstance(request, dict) else None
        if not ping and not setup:
            if version == 3:
                clip = RichPageClip.model_validate(request)
            elif version == 2:
                clip = RichXClip.model_validate(request)
            else:
                clip = Clip.model_validate(request)
    except (ValueError, RecursionError):
        return "blocked"
    if not cfg.catalog_path.is_file() or not cfg.policy_path.is_file():
        return "not_ready"
    try:
        if ping or setup:
            load_policy(cfg.policy_path)
            uri = cfg.catalog_path.resolve().as_uri() + "?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=2)) as conn:
                if current_version(conn) != max(MIGRATIONS):
                    return "not_ready"
                conn.execute("SELECT resource_id FROM resources LIMIT 0")
            if setup:
                return exchange(request, client)
            return "ready"
        if version == 3:
            return save_rich_page_clip(cfg, clip)
        return save_rich_x_clip(cfg, clip) if version == 2 else save_clip(cfg, clip)
    except (IdentityError, ValueError, UnicodeError):
        return "blocked"
    except PolicyLoadError:
        return "not_ready"
    except (OSError, sqlite3.Error, BackupWindowTimeout):
        return "retry"


def _expected_origin() -> str:
    default = f"chrome-extension://{DEFAULT_EXTENSION_ID}/"
    if default != ORIGIN:
        return ORIGIN
    return active_origin()


def serve(
    incoming: BinaryIO, outgoing: BinaryIO, origin: str, cfg: LibraryConfig,
    *, client: Client = "chrome",
) -> None:
    status = "blocked"
    if origin == _expected_origin():
        header = incoming.read(HEADER.size)
        if len(header) == HEADER.size:
            length = HEADER.unpack(header)[0]
            if 0 < length <= MAX_PACKET:
                body = incoming.read(length)
                if len(body) == length:
                    status = _handle(body, cfg, client)
    # No paths, titles, note content, identifiers or error details leave the host.
    data = json.dumps({"v": 1, "status": status}, separators=(",", ":")).encode()
    outgoing.write(HEADER.pack(len(data)) + data)
    outgoing.flush()


def main() -> None:
    logging.disable(logging.CRITICAL)
    # Only the signed launcher selects the receipt namespace. Never take it from a packet.
    args = sys.argv[1:]
    client: Client = "chrome"
    if args[:1] == ["--ego"]:
        client = "ego"
        args = args[1:]
    elif len(args) >= 2 and args[0] == "--client":
        client = args[1]
        args = args[2:]
    origin = args[0] if len(args) == 1 else ""
    outgoing = sys.stdout.buffer
    with open(os.devnull, "w") as silent, contextlib.redirect_stdout(silent):
        serve(sys.stdin.buffer, outgoing, origin, default_config(), client=client)


if __name__ == "__main__":
    main()
