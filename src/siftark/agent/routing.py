"""Bind a chat to one saved destination, never to an address sent by the UI."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

from siftark.policy import Policy
from siftark.policy.chat import ChatCatalog, Model, Provider, Selection
from siftark.policy.engine import LlmConfig
from siftark.policy.llm_options import options_for
from siftark.policy.secrets import secret_is_available
from siftark.summarize.llm import is_loopback_llm_url


class ChoiceError(Exception):
    """Only fixed, user-facing messages may leave this boundary."""

    category = "model_forbidden"


def catalog(policy: Policy) -> ChatCatalog:
    if policy.chat is not None:
        return policy.chat
    conf = policy.llm
    if conf is None:
        return ChatCatalog()
    opts = conf.options
    try:
        model = Model(
            id="original",
            name=conf.model[:80],
            model=conf.model,
            context=opts.context_window,
            output=min(opts.context_window - 1024, opts.max_output_tokens),
            wire=conf.wire,
            levels={
                "deepseek": ["off", "low", "high", "max"],
                "reasoning": ["off", "low", "medium", "high"],
                "compatible": ["off"],
            }[conf.wire],
        )
        p = Provider(
            id="original",
            name=(urlsplit(conf.base_url).hostname or "原有连接")[:80],
            url=conf.base_url,
            key_ref=conf.key_ref,
            allow_local_http=conf.allow_local_http,
            models=[model],
        )
    except ValueError:
        # A legacy malformed endpoint must not prevent opening settings to replace it.
        return ChatCatalog()
    return ChatCatalog(providers=[p], default=model.id)


def revision(policy: Policy) -> str:
    return hashlib.sha256(
        (
            catalog(policy).model_dump_json()
            + str(policy.permissions_default.cloud_processing)
            + repr(policy.llm)
        ).encode()
    ).hexdigest()


def _is_local_provider(p: Provider) -> bool:
    return p.allow_local_http and is_loopback_llm_url(p.url)


def connected(p: Provider) -> bool:
    if _is_local_provider(p):
        return (not p.key_ref) or secret_is_available(p.key_ref)
    return secret_is_available(p.key_ref)


def configured(policy: Policy, p: Provider, m: Model) -> LlmConfig:
    base = catalog(policy).limits or options_for(policy)
    return LlmConfig(
        provider="deepseek" if m.wire == "deepseek" else "openai",
        base_url=p.url,
        model=m.model,
        key_ref=p.key_ref,
        wire=m.wire,
        semantic_review=policy.llm.semantic_review if policy.llm else True,
        options=m.options(base),
        allow_local_http=p.allow_local_http,
    )


@dataclass(frozen=True)
class BoundChat:
    policy: Policy
    selection: Selection
    recipient: str
    label: str
    web: bool
    original: bool

    def check(self, current: Policy) -> None:
        # An unrelated edit (e.g. the next chat's default) must not affect this run.
        chat = catalog(current)
        try:
            provider, model = chat.select(self.selection.model)
        except ValueError:
            raise ChoiceError("模型已移除，请重新选择。") from None
        if (
            (not current.permissions_default.cloud_processing and not _is_local_provider(provider))
            or not provider.enabled
            or not connected(provider)
            or provider.recipient != self.recipient
            or not model.enabled
            or not model.tools
            or model.model != self.policy.llm.model
            or model.wire != self.policy.llm.wire
            or self.selection.effort not in model.levels
            or (self.web and not chat.web)
            or (self.selection.notes and not chat.notes)
            or (self.selection.calc and not chat.calc)
        ):
            raise ChoiceError("AI 设置已变更，本轮已停止。请核对后重试。")

    def metadata(self) -> dict:
        return {
            "model": self.selection.model,
            "effort": self.selection.effort,
            "recipient": self.recipient,
            "notes": self.selection.notes,
            "calc": self.selection.calc,
            "x_vault": self.selection.x_vault,
            "revision": self.selection.revision,
            "name": self.label,
        }


def original_connection(policy: Policy, p: Provider) -> bool:
    return (
        p.id == "original"
        and policy.llm is not None
        and p.url == policy.llm.base_url.rstrip("/")
        and p.key_ref == policy.llm.key_ref
    )


def bind(policy: Policy, selection: Selection, web: bool) -> BoundChat:
    chat = catalog(policy)
    if selection.revision != revision(policy):
        raise ChoiceError("模型设置已变更，请刷新后重新选择。")
    p, m = chat.select(selection.model)
    if not policy.permissions_default.cloud_processing and not _is_local_provider(p):
        raise ChoiceError("请在 AI 设置中允许云端处理。")
    if not (p.enabled and connected(p) and m.enabled and m.tools):
        raise ChoiceError("连接不可用，请检查密钥、模型状态和工具能力。")
    if selection.effort not in m.levels:
        raise ChoiceError("此模型不支持该思考档位，请重新选择。")
    if (
        web
        and not chat.web
        or selection.notes
        and not chat.notes
        or selection.calc
        and not chat.calc
    ):
        raise ChoiceError("本次选择超出 Agent 权限，请在 AI 设置中核对。")
    return BoundChat(
        replace(policy, llm=configured(policy, p, m)),
        selection,
        p.recipient,
        f"{p.name} · {m.name}",
        web,
        m.id == "original" and original_connection(policy, p),
    )
