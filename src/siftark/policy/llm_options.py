"""Editable model capabilities and bounded working allowances, without secrets."""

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
