"""本地决策模型（jev-style 类）的 policy 配置模型。

R12：把「本地化判别式决策模型」与生成式 LLM/云端 LLM 分开建模——
本模块的模型只做单次前向打分（yes/no 概率、多选、评分），不生成
文本、没有 KV cache，对硬件要求与嵌入模型同量级。

fail-closed 设计：policy 不写本块 = None，代码路径完全走现有规则；
enabled=False 或 base_url/model 配置非法时按 enabled=False 处理，
绝不假装未配置而实际生效。

字段速写：
- enabled：总开关，默认 False。只有显式 true 才允许 Jev 请求。
- base_url：必须回环（127.0.0.1 / localhost），禁止走网络。
- model_release：jev-style 的模型短名（如 ``jev-style-0.8b-decision-v3``；
  仅用于审计日志校验实际连上的模型）。
- timeout_ms：单次决策调用的硬超时；超时/连接拒绝/HTTP 非 2xx
  一律当模型缺席处理，调用侧回退到默认行为。
- confidence_threshold：判定「高置信」的阈值，sdk 返回的 confidence
  ≥ 该值时才允许走"自动"路径（如 D6 自动跳过）。
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator


class LocalDecisionModelOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    enabled: bool = False
    base_url: str = Field(default="http://127.0.0.1:8765", min_length=1)
    model_release: str = Field(default="jev-style-0.8b-decision-v3", min_length=1)
    timeout_ms: int = Field(default=2000, ge=200, le=10_000)
    confidence_threshold: float = Field(default=0.7, ge=0.5, le=0.95)

    @field_validator("base_url")
    @classmethod
    def loopback_only(cls, v: str) -> str:
        """只允许回环地址（铁律 5：本地服务仅回环；模型推理也应如此）。"""
        lowered = v.lower().strip()
        if not (
            lowered.startswith("http://127.0.0.1")
            or lowered.startswith("http://localhost")
            or lowered.startswith("http://[::1]")
        ):
            raise ValueError(f"local_decision_model.base_url must be loopback, got {v!r}")
        return v


__all__ = ["LocalDecisionModelOptions"]
