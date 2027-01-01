"""Chromium Native Messaging host supporting one-shot and persistent stdio framing."""

from __future__ import annotations

import contextlib
import ctypes
import json
import logging
import os
import plistlib
import re
import sqlite3
import struct
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

if TYPE_CHECKING:
    from siftark.desktop.bookmark_setup import Client
    from siftark.service.config import LibraryConfig

HOST_NAME = "app.siftark.clipper"
HEADER = struct.Struct("=I")
MAX_PACKET = 768 * 1024


def __getattr__(name: str) -> Any:
    if name == "ORIGIN":
        from siftark.service.user_config import DEFAULT_EXTENSION_ID

        return f"chrome-extension://{DEFAULT_EXTENSION_ID}/"
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def browser_clients():
    from siftark.desktop.bookmark_setup import browser_clients as _browser_clients

    return _browser_clients()


def default_config() -> LibraryConfig:
    from siftark.service.config import default_config as _default_config

    return _default_config()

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
    from siftark.service.user_config import load_user_config

    return f"chrome-extension://{load_user_config().extension_id}/"


# macOS app bundle stems whose canonical Chromium client ID differs from display/bundle name.
_MACOS_APP_BUNDLE_ALIASES: dict[str, str] = {
    "google chrome": "chrome",
    "brave browser": "brave",
    "microsoft edge": "edge",
}


def _parent_executable_path() -> str | None:
    """Return the spawning parent process executable path on macOS via libSystem."""
    if sys.platform != "darwin":
        return None
    try:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        buf = ctypes.create_string_buffer(4096)
        length = lib.proc_pidpath(os.getppid(), buf, len(buf))
    except (AttributeError, OSError):
        return None
    if not length or length <= 0:
        return None
    return buf.value.decode("utf-8", errors="replace") or None


def _outer_app_stem(exe_path: str) -> str | None:
    """Extract the outer macOS ``.app`` bundle stem from an executable or nested helper path."""
    for part in Path(exe_path).parts:
        if part.lower().endswith(".app") and len(part) > 4:
            return part[:-4]
    return None


def _infer_client_from_parent_path(parent_exe: str | None) -> tuple[Client | None, bool]:
    """Infer Chromium client ID from the spawning macOS bundle path.

    Returns ``(client_id, ambiguous)``. Exact alias/display-name tiers win over
    directory heuristics, and multiple matches within a tier fail closed as ambiguous.
    """
    if not parent_exe:
        return None, False
    stem = _outer_app_stem(parent_exe)
    if not stem:
        return None, False
    key = stem.strip().lower()
    if not key:
        return None, False
    specs = browser_clients()
    aliased = _MACOS_APP_BUNDLE_ALIASES.get(key)
    if aliased and aliased in specs:
        return aliased, False

    exact_display = [
        spec.id for spec in specs.values() if spec.display_name.strip().lower() == key
    ]
    if len(exact_display) == 1:
        return exact_display[0], False
    if len(exact_display) > 1:
        return None, True

    dir_matches = [
        spec.id
        for spec in specs.values()
        if key
        in {
            Path(spec.app_support_relpath).name.strip().lower(),
            spec.app_support_relpath.replace("/", " ").replace("-", " ").strip().lower(),
        }
    ]
    if len(dir_matches) == 1:
        return dir_matches[0], False
    if len(dir_matches) > 1:
        return None, True
    return None, False


def _handle(
    payload: bytes,
    cfg: LibraryConfig,
    client: Client,
    *,
    allow_setup: bool = True,
) -> dict[str, Any]:
    def _v1(status: str) -> dict[str, Any]:
        return {"v": 1, "status": status}

    def _v4_err(status: str, mode: object) -> dict[str, Any]:
        from siftark.service.browser_records import saved_as_for_mode, v4_receipt

        return v4_receipt(
            status,
            saved_as=saved_as_for_mode(mode if isinstance(mode, str) else None),
        )

    try:
        request = json.loads(payload.decode("utf-8"))
        if request == {"v": 1, "op": "capabilities"}:
            return _v1("v2")
        if request == {"v": 1, "op": "capabilities", "target": "v3"}:
            return _v1("v3")
        if request == {"v": 1, "op": "capabilities", "target": "v3_social"}:
            return _v1("v3_social")
        if request == {"v": 1, "op": "capabilities", "target": "v4_video"}:
            return _v1("v4_video")
        if request == {"v": 1, "op": "capabilities", "target": "v4_receipt"}:
            return _v1("v4_receipt")
        ping = request == {"v": 1, "op": "ping"}
        setup = isinstance(request, dict) and request.get("op") in (
            "claim_bookmarks", "confirm_bookmarks"
        )
        if setup and not allow_setup:
            return _v1("blocked")
        version = request.get("v") if isinstance(request, dict) else None
    except (ValueError, RecursionError):
        return _v1("blocked")
    if not ping and not setup:
        # Defer heavy clip/page Pydantic ingestion modules until op == "save".
        from siftark.identity import IdentityError
        from siftark.policy import PolicyLoadError
        from siftark.service.backup import BackupWindowTimeout
        from siftark.service.browser_clips import Clip, save_clip, save_rich_x_clip
        from siftark.service.browser_pages import save_rich_page_clip
        from siftark.service.browser_records import (
            RichPageClip,
            RichXClip,
            saved_as_for_mode,
            v4_receipt,
            validate_v4_save_request,
        )

        raw_mode = request.get("mode") if isinstance(request, dict) else None
        is_v4 = version == 4 and isinstance(request, dict) and request.get("op") == "save"
        if is_v4:
            try:
                clip, inner_version = validate_v4_save_request(request)
            except (ValueError, RecursionError):
                return _v4_err("blocked", raw_mode)
            if not cfg.catalog_path.is_file() or not cfg.policy_path.is_file():
                return _v4_err("not_ready", clip.mode)
            receipt_stats: dict[str, Any] = {}
            try:
                if inner_version == 4:
                    from siftark.service.video_intake import save_video_ingest

                    status, info = save_video_ingest(cfg, clip)
                    return v4_receipt(
                        status,
                        saved_as=str(info.get("saved_as", "video_ingest")),
                        queued_capture=bool(info.get("queued_capture", False)),
                        images_saved=int(info.get("images_saved", 0)),
                        images_failed=int(info.get("images_failed", 0)),
                    )
                if inner_version == 3:
                    status = save_rich_page_clip(cfg, clip, receipt_out=receipt_stats)
                elif inner_version == 2:
                    status = save_rich_x_clip(cfg, clip, receipt_out=receipt_stats)
                else:
                    status = save_clip(cfg, clip)
                return v4_receipt(
                    status,
                    saved_as=saved_as_for_mode(clip.mode),
                    queued_capture=bool(receipt_stats.get("queued_capture", False)),
                    images_saved=int(receipt_stats.get("images_saved", 0)),
                    images_failed=int(receipt_stats.get("images_failed", 0)),
                )
            except (IdentityError, ValueError, UnicodeError):
                return _v4_err("blocked", clip.mode)
            except PolicyLoadError:
                return _v4_err("not_ready", clip.mode)
            except (OSError, sqlite3.Error, BackupWindowTimeout):
                return _v4_err("retry", clip.mode)

        try:
            if version == 3:
                clip = RichPageClip.model_validate(request)
            elif version == 2:
                clip = RichXClip.model_validate(request)
            else:
                clip = Clip.model_validate(request)
        except (ValueError, RecursionError):
            return _v1("blocked")
        if not cfg.catalog_path.is_file() or not cfg.policy_path.is_file():
            return _v1("not_ready")
        try:
            if version == 3:
                return _v1(save_rich_page_clip(cfg, clip))
            return _v1(save_rich_x_clip(cfg, clip) if version == 2 else save_clip(cfg, clip))
        except (IdentityError, ValueError, UnicodeError):
            return _v1("blocked")
        except PolicyLoadError:
            return _v1("not_ready")
        except (OSError, sqlite3.Error, BackupWindowTimeout):
            return _v1("retry")
    if not cfg.catalog_path.is_file() or not cfg.policy_path.is_file():
        return _v1("not_ready")
    from siftark.catalog import MIGRATIONS, current_version
    from siftark.policy import PolicyLoadError, load_policy

    try:
        load_policy(cfg.policy_path)
        uri = cfg.catalog_path.resolve().as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=2)) as conn:
            if current_version(conn) != max(MIGRATIONS):
                return _v1("not_ready")
            conn.execute("SELECT resource_id FROM resources LIMIT 0")
        if setup:
            from siftark.desktop.bookmark_setup import exchange

            return _v1(exchange(request, client))
        return _v1("ready")
    except (ValueError, UnicodeError):
        return _v1("blocked")
    except PolicyLoadError:
        return _v1("not_ready")
    except (OSError, sqlite3.Error):
        return _v1("retry")


def _expected_origin() -> str:
    if "ORIGIN" in globals():
        from siftark.service.user_config import DEFAULT_EXTENSION_ID

        default = f"chrome-extension://{DEFAULT_EXTENSION_ID}/"
        if globals()["ORIGIN"] != default:
            return globals()["ORIGIN"]
    return active_origin()


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _write_reply(outgoing: BinaryIO, reply: dict[str, Any]) -> bool:
    # No paths, titles, note content, identifiers or error details leave the host.
    data = json.dumps(reply, separators=(",", ":")).encode()
    try:
        outgoing.write(HEADER.pack(len(data)) + data)
        outgoing.flush()
    except BrokenPipeError:
        return False
    return True


def _write_status(outgoing: BinaryIO, status: str) -> bool:
    return _write_reply(outgoing, {"v": 1, "status": status})


def serve(
    incoming: BinaryIO,
    outgoing: BinaryIO,
    origin: str,
    cfg: LibraryConfig,
    *,
    client: Client = "chrome",
    allow_setup: bool = True,
    cfg_loader: Callable[[], LibraryConfig] | None = None,
) -> None:
    if origin != _expected_origin():
        _write_status(outgoing, "blocked")
        return
    session_root = cfg.library_root.resolve()
    sent_any = False
    while True:
        header = _read_exact(incoming, HEADER.size)
        if not header:
            if not sent_any:
                _write_status(outgoing, "blocked")
            return
        if len(header) != HEADER.size:
            _write_status(outgoing, "blocked")
            return
        length = HEADER.unpack(header)[0]
        if length <= 0 or length > MAX_PACKET:
            _write_status(outgoing, "blocked")
            return
        body = _read_exact(incoming, length)
        if len(body) != length:
            _write_status(outgoing, "blocked")
            return
        if origin != _expected_origin():
            # Mid-session authorization change invalidates cached capabilities; emit
            # retry so the extension disconnects and retains the clip for a fresh
            # handshake (which fails closed with blocked if origin remains unauthorized).
            _write_status(outgoing, "retry" if sent_any else "blocked")
            return
        current_cfg = cfg
        if cfg_loader is not None:
            current_cfg = cfg_loader()
            if current_cfg.library_root.resolve() != session_root:
                _write_status(outgoing, "retry")
                return
        reply = _handle(body, current_cfg, client, allow_setup=allow_setup)
        if not _write_reply(outgoing, reply):
            return
        sent_any = True


def main() -> None:
    logging.disable(logging.CRITICAL)
    # Only the signed launcher or parent browser bundle selects the receipt namespace.
    # Never take it from a packet.
    args = sys.argv[1:]
    client: Client = "chrome"
    explicit_client = False
    if args[:1] == ["--ego"]:
        client = "ego"
        explicit_client = True
        args = args[1:]
    elif len(args) >= 2 and args[0] == "--client":
        client = args[1]
        explicit_client = True
        args = args[2:]
    origin = args[0] if len(args) == 1 else ""
    outgoing = sys.stdout.buffer
    with open(os.devnull, "w") as silent, contextlib.redirect_stdout(silent):
        allow_setup = True
        if not explicit_client:
            inferred, ambiguous = _infer_client_from_parent_path(_parent_executable_path())
            if ambiguous:
                allow_setup = False
            elif inferred is not None:
                client = inferred
        serve(
            sys.stdin.buffer,
            outgoing,
            origin,
            default_config(),
            client=client,
            allow_setup=allow_setup,
            cfg_loader=default_config,
        )


if __name__ == "__main__":
    main()
