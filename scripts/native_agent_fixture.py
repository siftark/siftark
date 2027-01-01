"""Drive SDK/guardrails with synthetic text in a new test-only GPUI library.

The test interpreter is selected by the development binary. Signed bundles
always use their private runtime. No provider, credentials or network.
"""

from __future__ import annotations

import asyncio
import json
import shlex
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import httpx
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from siftark.application.workspace import Workspace
from siftark.desktop.bridge import capture, serve
from siftark.service import ClipService, LibraryConfig

ARGS = ["-I", "-B", "-u", "-m", "siftark.desktop.bridge", "--root"]
MARKER = ".native-agent-fixture"


def prepare(root: Path) -> None:
    root.mkdir(mode=0o700)
    (root / MARKER).write_text("synthetic\n")
    path = root / "沿河散步.md"
    path.write_text("清晨，树影沿着河岸不断移动。走到石桥，再回头看一眼。\n")
    workspace = Workspace(ClipService(LibraryConfig(root)))
    try:
        capture(workspace, "https://walk.example/river", "", "page", str(path))
    finally:
        workspace.close()
    command = shlex.join([sys.executable, "-I", "-B", "-u", str(Path(__file__).resolve())])
    launcher = root / "test-python"
    launcher.write_text("#!/bin/sh\nexec " + command + ' "$@"\n')
    launcher.chmod(0o700)


def run(root: Path) -> None:
    if (root / MARKER).read_text() != "synthetic\n":
        raise ValueError("missing test marker")
    attempts = 0

    async def fixture(messages, info):
        nonlocal attempts
        review = {"valid": True, "issues": []}
        if not info.output_tools:
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        tool = info.output_tools[0]
        if "valid" in tool.parameters_json_schema.get("properties", {}):
            return ModelResponse(parts=[ToolCallPart(tool.name, review)])
        attempts += 1
        if attempts == 4:
            await asyncio.sleep(20)  # the Stop button must interrupt this call
        if "只看新问题" in str(messages):
            if "树影有什么变化" in str(messages):
                raise AssertionError("the previous session leaked into the new question")
            return ModelResponse(
                parts=[ToolCallPart(tool.name, {"answer_md": "树影沿着河岸不断移动。[来源1]"})]
            )
        answer = {
            2: "清晨，树影沿着河岸不断移动。[来源1]",
            3: "走到石桥时，回头看一眼。[来源1]",
        }.get(attempts, "没有这个出处的草稿。[来源999]")
        return ModelResponse(parts=[ToolCallPart(tool.name, {"answer_md": answer})])

    if root.name in ("models", "models-small"):
        from siftark.application.settings import edit_policy
        from siftark.policy import network

        if Path.home().resolve() != root.parent / ("home-" + root.name):
            raise ValueError("isolated credentials directory required")

        def mock(request: httpx.Request) -> httpx.Response:
            assert request.url.host in {"reader.example", "engine.example"}
            payload = json.loads(request.content)
            if not payload.get("tools"):
                message = {"content": '{"valid":true,"issues":[]}'}
            else:
                names = [t["function"]["name"] for t in payload["tools"]]
                ping = names == ["ping"]
                if not ping:
                    assert payload["model"] == "library/research-pro:2"
                    assert payload["reasoning_effort"] == "high"
                    assert "search_public_web" not in names
                    assert "execute_command" not in names and "read_notes" in names
                    assert "max_completion_tokens" in payload and "thinking" not in payload
                    base = [m for m in payload["messages"] if m["role"] == "system"]
                    text = json.dumps([base, payload["tools"]], ensure_ascii=False)
                    ascii_count = sum(c.isascii() for c in text)
                    estimate = len(text) - ascii_count + ascii_count // 4
                    print("system+tools estimate", estimate, file=sys.stderr)
                    assert 3600 <= estimate <= 5200, "recalibrate SYSTEM_AND_TOOLS_ESTIMATE"
                args = {} if ping else {"answer_md": "树影沿着河岸不断移动。[来源1]"}
                message = {"content": None, "tool_calls": [{
                    "id": "test-1", "type": "function", "function": {
                        "name": names[0] if ping else "final_result",
                        "arguments": json.dumps(args),
                    },
                }]}
            return httpx.Response(200, json={
                "choices": [{"message": message, "finish_reason":
                             "tool_calls" if message.get("tool_calls") else "stop"}],
                "usage": {"prompt_tokens": 300, "completion_tokens": 40},
            })

        with redirect_stdout(sys.stderr), patch.object(
            network, "_default_resolver", lambda _: ["93.184.216.34"]
        ):
            service = ClipService(LibraryConfig(root), transport=httpx.MockTransport(mock))
            path = Path.home() / ".secrets" / "fixture-only"
            path.parent.mkdir(mode=0o700)
            path.write_text("placeholder")
            with edit_policy(service) as policy:
                policy["permissions_default"]["cloud_processing"] = True
                policy["llm"] = {
                    "provider": "deepseek", "base_url": "https://engine.example/v1",
                    "key_ref": str(path), "model": "DeepSeek Chat",
                }
            workspace = Workspace(service)
            try:
                serve(workspace, sys.stdin, sys.__stdout__)
            finally:
                workspace.close()
        return

    channel = sys.stdout
    with redirect_stdout(sys.stderr):
        workspace = Workspace(ClipService(LibraryConfig(root)), agent_model=FunctionModel(fixture))
        try:
            serve(workspace, sys.stdin, channel)
        finally:
            workspace.close()


if __name__ == "__main__":
    args = sys.argv[1:]
    if len(args) != 1 and args[:-1] != ARGS:
        raise SystemExit("use a fresh temporary library")
    root = Path(args[-1]).resolve()
    if not any(
        root.is_relative_to(p.resolve()) for p in (Path("/tmp"), Path(tempfile.gettempdir()))
    ):
        raise SystemExit("only temporary libraries are supported")
    if len(args) == 1:
        prepare(root)
    else:
        run(root)
