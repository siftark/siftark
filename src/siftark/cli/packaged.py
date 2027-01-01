"""Double-allowlisted CLI dispatcher for packaged ``Contents/Resources/bin/siftark``.

Strictly forbids:
- human approval commands (``approve``, ``approve-request``)
- direct privileged execution (``deep-read``, ``vision-sample``)
- destructive/backup/policy/GUI/file-import commands
- any ``--root`` override flag variant
"""

from __future__ import annotations

import re
import sys
from collections.abc import Sequence

__all__ = [
    "ALLOWED_TOP_LEVEL",
    "_FORBIDDEN_PACKAGED_COMMANDS",
    "is_root_override",
    "main",
]

_SAFE_CMD_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")

_FORBIDDEN_PACKAGED_COMMANDS = frozenset(
    {
        "approve",
        "approve-request",
        "deep-read",
        "vision-sample",
        "backup",
        "restore-check",
        "restore-backup",
        "delete",
        "purge",
        "init",
        "policy",
        "worker",
        "run-stages",
        "gui",
        "native",
        "ui",
        "import",
        "import-file",
        "import-video",
        "drill",
        "export",
        "report",
        "snapshot",
        "retry",
        "refetch",
        "repair-images",
        "backfill-sites",
        "check-link",
        "set-intent",
        "approvals",
        "asr-probe",
        "read",
        "ask",
    }
)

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
        "reindex",
    }
)

_ALLOWED_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "resources": frozenset({"list", "resolve", "inspect"}),
    "video": frozenset({"status", "transcribe"}),
    "actions": frozenset({"get", "list"}),
    "jobs": frozenset({"get", "list"}),
    "documents": frozenset({"read"}),
    "mcp": frozenset({"serve", "config"}),
    "embeddings": frozenset({"status", "download", "reindex"}),
}


def _has_flag(argv: Sequence[str], flag: str) -> bool:
    for arg in argv:
        if arg == "--":
            return False
        if arg == flag:
            return True
    return False


def _validate_plugin_entry(entry: str) -> tuple[str, str | None] | None:
    if not isinstance(entry, str) or not entry:
        return None
    if ":" in entry:
        cmd, sub = entry.split(":", 1)
        if not (_SAFE_CMD_RE.fullmatch(cmd) and _SAFE_CMD_RE.fullmatch(sub)):
            return None
        if (
            cmd in _FORBIDDEN_PACKAGED_COMMANDS
            or sub in _FORBIDDEN_PACKAGED_COMMANDS
            or cmd in ALLOWED_TOP_LEVEL
        ):
            return None
        return cmd, sub
    if not _SAFE_CMD_RE.fullmatch(entry):
        return None
    if entry in _FORBIDDEN_PACKAGED_COMMANDS or entry in ALLOWED_TOP_LEVEL:
        return None
    return entry, None


def _effective_allowlists() -> tuple[frozenset[str], dict[str, frozenset[str]]]:
    from siftark.plugins import get_plugins

    top = set(ALLOWED_TOP_LEVEL)
    subs: dict[str, set[str]] = {k: set(v) for k, v in _ALLOWED_SUBCOMMANDS.items()}
    for plugin in get_plugins():
        for entry in plugin.packaged_cli_commands:
            parsed = _validate_plugin_entry(entry)
            if parsed is None:
                continue
            cmd, sub = parsed
            top.add(cmd)
            if sub is not None:
                subs.setdefault(cmd, set()).add(sub)
    return frozenset(top), {k: frozenset(v) for k, v in subs.items()}


def is_root_override(argv: Sequence[str]) -> bool:
    for arg in argv:
        if arg == "--":
            return False
        if (
            arg == "--ro"
            or arg.startswith("--ro=")
            or arg == "--roo"
            or arg.startswith("--roo=")
            or arg == "--root"
            or arg.startswith("--root=")
            or (
                arg.startswith("--ro")
                and (arg[2:].startswith("=") or "root".startswith(arg[2:]))
            )
        ):
            return True
    return False


def _is_allowed(argv: Sequence[str]) -> bool:
    if not argv or is_root_override(argv):
        return False
    allowed_top, allowed_sub = _effective_allowlists()
    head = argv[0]
    if head in _FORBIDDEN_PACKAGED_COMMANDS or head not in allowed_top:
        return False
    if head in allowed_sub and (len(argv) < 2 or argv[1] not in allowed_sub[head]):
        return False
    if (
        head not in ALLOWED_TOP_LEVEL
        and len(argv) >= 2
        and argv[1] in _FORBIDDEN_PACKAGED_COMMANDS
    ):
        return False
    if head == "video" and argv[1] == "transcribe" and not _has_flag(argv[2:], "--request"):
        return False
    return not (
        head in ("capture", "summary", "translate", "index")
        and not _has_flag(argv[1:], "--request")
    )


def main(argv: Sequence[str] | None = None) -> int:
    from siftark.cli.machine import emit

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
    if args[0] == "reindex" or args[:2] == ["embeddings", "reindex"]:
        import sqlite3

        from siftark.cli.machine import _schema_mismatch_exit
        from siftark.service import default_config

        cfg = default_config()
        if not cfg.library_root.is_dir() or not cfg.catalog_path.is_file():
            return emit(
                op="embeddings.reindex",
                ok=False,
                state="error",
                error={
                    "code": "catalog_missing",
                    "message": "尚未找到资料库索引文件，reindex 不会自动创建空库。",
                },
            )
        try:
            mismatch = _schema_mismatch_exit(cfg, "embeddings.reindex")
        except sqlite3.DatabaseError:
            return emit(
                op="embeddings.reindex",
                ok=False,
                state="error",
                error={
                    "code": "corrupt_catalog",
                    "message": "资料库索引文件已损坏或无法读取，请先检查或从备份恢复。",
                },
            )
        if mismatch is not None:
            return mismatch

    from siftark.cli.app import main as app_main

    return int(app_main(args, forbid_root_override=True))


if __name__ == "__main__":
    raise SystemExit(main())
