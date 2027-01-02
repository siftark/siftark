"""Generate ready-to-paste MCP configs for Claude Desktop, Claude Code, Cursor, and Codex."""

from __future__ import annotations

import json
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any

from siftark.paths import claude_desktop_config_hint

__all__ = ["build_mcp_config", "resolve_mcp_command"]


def resolve_mcp_command() -> tuple[str, list[str]]:
    """Resolve the cleanest command/args to launch ``siftark mcp serve`` on this machine."""
    exe = Path(sys.executable).resolve()
    if exe.parent.parent.name == "runtime":
        bundled_cli = exe.parents[2] / "bin" / "siftark"
        if bundled_cli.is_file():
            return str(bundled_cli), ["mcp", "serve"]
    which_siftark = shutil.which("siftark")
    if which_siftark:
        return which_siftark, ["mcp", "serve"]
    sibling = Path(sys.executable).parent / "siftark"
    if sibling.is_file():
        return str(sibling), ["mcp", "serve"]
    return str(exe), ["-m", "siftark.mcp_server.server"]


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def build_mcp_config(library_root: Path | str) -> dict[str, Any]:
    """Return structured ready-to-paste MCP configs for the 4 major AI coding/chat clients."""
    root_str = str(Path(library_root).expanduser().resolve())
    command, args = resolve_mcp_command()
    env = {"SIFTARK_LIBRARY_ROOT": root_str}

    json_block = {
        "mcpServers": {
            "siftark": {
                "command": command,
                "args": args,
                "env": env,
            }
        }
    }
    json_snippet = json.dumps(json_block, ensure_ascii=False, indent=2)

    cli_parts = [
        "claude",
        "mcp",
        "add",
        "--transport",
        "stdio",
        "-e",
        f"SIFTARK_LIBRARY_ROOT={root_str}",
        "siftark",
        "--",
        command,
        *args,
    ]
    claude_code_snippet = " ".join(shlex.quote(part) for part in cli_parts)

    toml_args = ", ".join(_toml_str(a) for a in args)
    codex_snippet = "\n".join(
        [
            "[mcp_servers.siftark]",
            f"command = {_toml_str(command)}",
            f"args = [{toml_args}]",
            "",
            "[mcp_servers.siftark.env]",
            f"SIFTARK_LIBRARY_ROOT = {_toml_str(root_str)}",
        ]
    )

    clients = [
        {
            "id": "claude_desktop",
            "name": "Claude Desktop",
            "format": "json",
            "path_hint": claude_desktop_config_hint(),
            "snippet": json_snippet,
        },
        {
            "id": "claude_code",
            "name": "Claude Code",
            "format": "cli",
            "path_hint": "Run in terminal",
            "snippet": claude_code_snippet,
        },
        {
            "id": "cursor",
            "name": "Cursor",
            "format": "json",
            "path_hint": "~/.cursor/mcp.json",
            "snippet": json_snippet,
        },
        {
            "id": "codex",
            "name": "Codex",
            "format": "toml",
            "path_hint": "~/.codex/config.toml",
            "snippet": codex_snippet,
        },
    ]
    return {
        "library_root": root_str,
        "command": " ".join(shlex.quote(p) for p in (command, *args)),
        "clients": clients,
    }
