"""Double-allowlisted CLI dispatcher for packaged ``Contents/Resources/bin/siftark``.

Strictly forbids:
- human approval commands (``approve``, ``approve-request``)
- direct privileged execution (``deep-read``, ``vision-sample``)
- destructive/backup/policy/GUI/file-import commands
- any ``--root`` override flag variant
"""

from __future__ import annotations

import sys
from collections.abc import Sequence

from siftark.cli.machine import emit
from siftark.plugins import get_plugins

__all__ = ["ALLOWED_TOP_LEVEL", "is_root_override", "main"]

ALLOWED_TOP_LEVEL = frozenset(
    {
        "version",
        "capabilities",
        "doctor",
        "resources",
        "video",
        "actions",
        "jobs",
        "search",
        "documents",
        "capture",
        "summary",
        "translate",
        "index",
        "mcp",
        "embeddings",
    }
)

_ALLOWED_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "resources": frozenset({"list", "resolve", "inspect"}),
    "video": frozenset({"status", "transcribe"}),
    "actions": frozenset({"get", "list"}),
    "jobs": frozenset({"get", "list"}),
    "documents": frozenset({"read"}),
    "mcp": frozenset({"serve", "config"}),
    "embeddings": frozenset({"status", "download"}),
}


def _effective_allowlists() -> tuple[frozenset[str], dict[str, frozenset[str]]]:
    top = set(ALLOWED_TOP_LEVEL)
    subs: dict[str, set[str]] = {k: set(v) for k, v in _ALLOWED_SUBCOMMANDS.items()}
    for plugin in get_plugins():
        for entry in plugin.packaged_cli_commands:
            if ":" in entry:
                cmd, sub = entry.split(":", 1)
                if cmd and sub:
                    top.add(cmd)
                    subs.setdefault(cmd, set()).add(sub)
            elif entry:
                top.add(entry)
    return frozenset(top), {k: frozenset(v) for k, v in subs.items()}


def is_root_override(argv: Sequence[str]) -> bool:
    return any(
        arg == "--ro"
        or arg.startswith("--ro=")
        or arg == "--roo"
        or arg.startswith("--roo=")
        or arg == "--root"
        or arg.startswith("--root=")
        or (arg.startswith("--ro") and (arg[2:].startswith("=") or "root".startswith(arg[2:])))
        for arg in argv
    )


def _is_allowed(argv: Sequence[str]) -> bool:
    if not argv or is_root_override(argv):
        return False
    allowed_top, allowed_sub = _effective_allowlists()
    head = argv[0]
    if head not in allowed_top:
        return False
    if head in allowed_sub and (len(argv) < 2 or argv[1] not in allowed_sub[head]):
        return False
    if head == "video" and argv[1] == "transcribe" and "--request" not in argv[2:]:
        return False
    return not (
        head in ("capture", "summary", "translate", "index") and "--request" not in argv[1:]
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if is_root_override(args):
        return emit(
            op="cli.packaged",
            ok=False,
            state="forbidden",
            error={
                "code": "root_override_forbidden",
                "message": "正式安装包命令行不允许覆盖资料库路径。",
            },
        )
    if not _is_allowed(args):
        return emit(
            op="cli.packaged",
            ok=False,
            state="forbidden",
            error={
                "code": "command_not_allowed",
                "message": "此命令未对外部自动化开放；敏感授权请在 Siftark 桌面确认。",
            },
        )
    from siftark.cli.app import main as app_main

    return int(app_main(args, forbid_root_override=True))


if __name__ == "__main__":
    raise SystemExit(main())
