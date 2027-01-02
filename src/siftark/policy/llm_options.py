"""Editable model capabilities and bounded working allowances, without secrets."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, model_validator


class LlmOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    display_name: str = Field(default="DeepSeek Flash", min_length=1, max_length=80)
    context_window: int = Field(default=1_048_576, ge=1_024, le=16_777_216)
    max_input_tokens: int = Field(default=983_040, ge=1_024, le=16_777_216)
    max_output_tokens: int = Field(default=393_216, ge=1, le=16_777_215)
    answer_max_tokens: int = Field(default=8_192, ge=1, le=16_777_215)
    review_max_tokens: int = Field(default=65_536, ge=1, le=16_777_215)
    review_thinking: bool = True
    request_timeout_s: int = Field(default=90, ge=15, le=600)
    max_model_calls: int = Field(default=8, ge=2, le=16)
    max_tool_calls: int = Field(default=20, ge=1, le=40)
    run_input_tokens: int = Field(default=450_000, ge=1_024, le=16_777_216)
    run_output_tokens: int = Field(default=229_376, ge=1_024, le=6_291_456)

    @model_validator(mode="before")
    @classmethod
    def _scale_omitted_for_smaller_context(cls, data):
        """Scale omitted dependent token limits for smaller local context windows (e.g. 32K/64K).

        Explicitly provided fields are never overwritten, so incoherent explicit
        configurations (and impossibly small windows like ``context_window=1024``)
        still fail ``coherent_limits``.
        """
        if not isinstance(data, dict):
            return data
        ctx = data.get("context_window")
        if type(ctx) is not int or ctx < 2_048 or ctx >= 1_048_576:
            return data
        scaled = dict(data)
        default_max_out = min(393_216, max(1_024, ctx // 4))
        max_out = scaled.get("max_output_tokens")
        if max_out is None:
            max_out = default_max_out
            scaled["max_output_tokens"] = max_out
        eff_max_out = max_out if type(max_out) is int and max_out >= 1 else default_max_out

        answer_max = scaled.get("answer_max_tokens")
        if answer_max is None:
            answer_max = min(8_192, eff_max_out, max(1_024, ctx // 8))
            scaled["answer_max_tokens"] = answer_max
        eff_answer = answer_max if type(answer_max) is int else 8_192

        review_max = scaled.get("review_max_tokens")
        if review_max is None:
            review_max = min(65_536, eff_max_out, max(1_024, ctx // 4))
            scaled["review_max_tokens"] = review_max
        eff_review = review_max if type(review_max) is int else 65_536

        largest_out = max(eff_answer, eff_review)
        if "max_input_tokens" not in scaled:
            scaled["max_input_tokens"] = max(1_024, min(983_040, ctx - largest_out))
        eff_max_in = (
            scaled["max_input_tokens"]
            if type(scaled.get("max_input_tokens")) is int
            else max(1_024, ctx - largest_out)
        )
        if "run_input_tokens" not in scaled:
            scaled["run_input_tokens"] = min(16_777_216, max(eff_max_in, min(450_000, ctx * 4)))
        if "run_output_tokens" not in scaled:
            scaled["run_output_tokens"] = min(
                6_291_456, max(1_024, largest_out, min(229_376, eff_max_out * 4))
            )
        return scaled

    @classmethod
    def for_context(cls, context_window: int, **overrides) -> LlmOptions:
        """Build sensible bounded options for a model with the given context window."""
        return cls(context_window=context_window, **overrides)

    @model_validator(mode="after")
    def coherent_limits(self):
        largest_output = max(self.answer_max_tokens, self.review_max_tokens)
        if largest_output > self.max_output_tokens:
            raise ValueError("回答或核对额度不能超过模型最大输出")
        if self.max_input_tokens + largest_output > self.context_window:
            raise ValueError("最大输入与单次输出之和不能超过上下文窗口")
        if self.run_output_tokens < largest_output:
            raise ValueError("本轮累计输出上限不能低于单次输出额度")
        return self


def options_for(policy) -> LlmOptions:
    configured = getattr(policy, "llm", None)
    return configured.options if configured else LlmOptions()


#: Built-in loopback presets for local OpenAI-compatible LLM servers (opt-in HTTP).
LOCAL_LLM_PRESETS: tuple[dict[str, str | bool], ...] = (
    {
        "id": "ollama",
        "name": "Ollama (Local)",
        "url": "http://127.0.0.1:11434/v1",
        "allow_local_http": True,
    },
    {
        "id": "lmstudio",
        "name": "LM Studio (Local)",
        "url": "http://127.0.0.1:1234/v1",
        "allow_local_http": True,
    },
    {
        "id": "omlx",
        "name": "oMLX (Local)",
        "url": "http://127.0.0.1:8000/v1",
        "allow_local_http": True,
    },
)
