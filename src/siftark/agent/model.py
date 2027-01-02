"""Bridge the configured provider to Pydantic AI (R05-T01)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence
from threading import Event
from typing import Any

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    SystemPromptPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage

from siftark.policy import PermissionDenied
from siftark.policy.chat import valid_model_id
from siftark.summarize.llm import DeepSeekLlmProvider, LlmError, strip_thinking_tags


class AgentModelError(RuntimeError):
    """Only fixed, safe categories and messages cross the model boundary."""

    def __init__(self, category: str, message: str = "AI 暂时无法完成回答，请稍后重试。"):
        self.category = category
        super().__init__(message)


def _messages(messages: Sequence[ModelMessage], instructions: str | None) -> list[dict]:
    result: list[dict] = []
    if instructions:
        result.append({"role": "system", "content": instructions})
    for message in messages:
        if isinstance(message, ModelRequest):
            for part in message.parts:
                if isinstance(part, SystemPromptPart):
                    result.append({"role": "system", "content": part.content})
                elif isinstance(part, UserPromptPart):
                    if not isinstance(part.content, str):
                        raise AgentModelError("unsupported_input")
                    result.append({"role": "user", "content": part.content})
                elif isinstance(part, ToolReturnPart):
                    result.append(
                        {
                            "role": "tool",
                            "tool_call_id": part.tool_call_id,
                            "content": part.model_response_str(),
                        }
                    )
                elif isinstance(part, RetryPromptPart):
                    item = {
                        "role": "tool" if part.tool_name else "user",
                        "content": part.model_response(),
                    }
                    if part.tool_name:
                        item["tool_call_id"] = part.tool_call_id
                    result.append(item)
                else:
                    raise AgentModelError("unsupported_input")
        else:
            text = "".join(p.content for p in message.parts if isinstance(p, TextPart))
            calls = [
                {
                    "id": p.tool_call_id,
                    "type": "function",
                    "function": {"name": p.tool_name, "arguments": p.args_as_json_str()},
                }
                for p in message.parts
                if isinstance(p, ToolCallPart)
            ]
            item: dict[str, Any] = {"role": "assistant", "content": text or None}
            thinking = [p.content for p in message.parts if isinstance(p, ThinkingPart)]
            if thinking:
                item["reasoning_content"] = "".join(thinking)
            if calls:
                item["tool_calls"] = calls
            if text or calls:
                result.append(item)
    # A malicious tool result must not grow the outgoing payload without bound.
    if len(json.dumps(result, ensure_ascii=False)) > 4_194_304:
        raise AgentModelError("context_limit", "这段对话过长，请新建对话继续。")
    return result


def _response(doc: dict, model_name: str, *, replay: bool = False) -> ModelResponse:
    try:
        choice = doc["choices"][0]
        # Even parseable JSON is incomplete when the provider says it ran out
        # of output. Stop before the SDK can accept it or retry its formatting.
        if choice.get("finish_reason") == "length":
            raise AgentModelError("output_truncated", "AI 未完整返回结果，请重试。")
        if choice.get("finish_reason") in ("aborted", "insufficient_system_resource"):
            raise AgentModelError("upstream_error")
        if choice.get("finish_reason") == "content_filter":
            raise AgentModelError("model_refused")
        if choice.get("finish_reason") not in (None, "stop", "tool_calls"):
            raise AgentModelError("decode_error")
        message = choice["message"]
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            raise ValueError
        if isinstance(content, str):
            content = strip_thinking_tags(content)
        parts = [TextPart(content)] if content else []
        # SDK messages live only for this run. Never add reasoning to conversation
        # history, the evidence reviewer, usage or progress.
        if replay and "reasoning_content" in message:
            reasoning = message["reasoning_content"]
            if not isinstance(reasoning, str) or len(reasoning) > 1_600_000:
                raise ValueError
            parts.insert(0, ThinkingPart(content=reasoning))
        calls = message.get("tool_calls") or []
        if not isinstance(calls, list) or len(calls) > 20:
            raise ValueError
        for call in calls:
            function = call["function"]
            name, arguments, call_id = function["name"], function["arguments"], call["id"]
            if not all(isinstance(v, str) and v for v in (name, arguments, call_id)):
                raise ValueError
            if len(arguments) > 80_000:
                raise ValueError
            parts.append(ToolCallPart(name, arguments, call_id))
        if (not calls and not content) or len(content or "") > 80_000:
            raise ValueError
        usage = doc.get("usage")
        if usage is None:
            usage = {}
        if not isinstance(usage, dict):
            raise ValueError
        raw_tokens = (usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0))
        tokens = [0 if v is None else v for v in raw_tokens]
        if any(type(v) is not int or v < 0 for v in tokens):
            raise ValueError
        return ModelResponse(
            parts,
            model_name=model_name,
            provider_name="configured-chat",
            usage=RequestUsage(input_tokens=tokens[0], output_tokens=tokens[1]),
        )
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise AgentModelError("decode_error", "AI 返回了无法读取的结果，请重试。") from exc


def create_agent_model(
    provider: DeepSeekLlmProvider,
    *,
    on_request: Callable[[], None] | None = None,
    cancel_event: Event | None = None,
) -> FunctionModel:
    """Use only the configured cloud model, without a fallback provider."""
    if not isinstance(provider, DeepSeekLlmProvider) or not valid_model_id(provider.model_id):
        raise AgentModelError("model_forbidden", "请在 AI 设置中检查模型 ID。")

    async def request(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if cancel_event is not None and cancel_event.is_set():
            raise AgentModelError("cancelled", "已停止这次回答。")
        tools = [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description or "",
                    "parameters": tool.parameters_json_schema,
                },
            }
            for tool in [*info.function_tools, *info.output_tools]
        ]
        instructions = info.instructions or ""
        if info.output_tools and not info.allow_text_output:
            instructions += (
                "\n最终结果必须通过结果工具返回，不能直接输出文字。请严格按工具参数结构填写："
                + "、".join(tool.name for tool in info.output_tools)
                + "。若结果含 points，必须单独填写 points 数组，不能把主题列表塞入 answer_md。"
            )
        loop = asyncio.get_running_loop()
        settings = info.model_settings or {}
        extra = settings.get("extra_body") or {}
        thinking_mode = extra.get("thinking", {}).get("type") == "enabled"
        replay = bool(thinking_mode and tools and provider.wire == "deepseek")

        async def before_request() -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise AgentModelError("cancelled", "已停止这次回答。")
            if on_request is not None:
                on_request()

        def before_request_from_worker() -> None:
            # Cost callbacks may write SQLite on the Agent's originating thread.
            asyncio.run_coroutine_threadsafe(before_request(), loop).result()

        try:
            doc = await asyncio.to_thread(
                provider.agent_complete,
                _messages(messages, instructions),
                tools=tools,
                on_request=before_request_from_worker,
                max_tokens=settings.get("max_tokens"),
                require_tool=bool(info.output_tools and not info.allow_text_output),
                thinking_mode=thinking_mode,
                effort=extra.get("reasoning_effort"),
                timeout_s=provider.policy.llm.options.request_timeout_s,
            )
        except PermissionDenied as exc:
            raise AgentModelError("cloud_not_allowed", "请在 AI 设置中允许处理收藏文本。") from exc
        except LlmError as exc:
            allowed = {
                "key_missing",
                "key_invalid",
                "model_forbidden",
                "model_unavailable",
                "timeout",
                "upstream_error",
                "decode_error",
                "context_limit",
                "input_limit",
                "endpoint_forbidden",
            }
            category = exc.category if exc.category in allowed else "upstream_error"
            raise AgentModelError(category) from exc
        if cancel_event is not None and cancel_event.is_set():
            raise AgentModelError("cancelled", "已停止这次回答。")
        return _response(doc, provider.model_id or "configured-chat", replay=replay)

    return FunctionModel(request, model_name=provider.model_id)
