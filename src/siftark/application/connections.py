"""Management of native model connections. Secrets never make a round trip."""

from __future__ import annotations

import os
import tempfile
from dataclasses import asdict, replace
from urllib.parse import urlsplit

from pydantic import SecretStr, ValidationError

from siftark.agent.routing import (
    ChoiceError,
    catalog,
    configured,
    connected,
    original_connection,
    revision,
)
from siftark.application.settings import edit_policy
from siftark.jobs import new_ulid
from siftark.policy import (
    NetworkForbidden,
    Policy,
    PolicyEngine,
    default_secrets_dir,
    permission_scope,
)
from siftark.policy.chat import (
    ChatCatalog,
    Label,
    Model,
    ModelSpec,
    Provider,
    endpoint,
    is_loopback_http_url,
)
from siftark.policy.llm_options import options_for
from siftark.policy.network import literal_is_internal
from siftark.summarize.llm import DeepSeekLlmProvider, LlmError


def summary(policy: Policy) -> dict:
    chat = catalog(policy)
    return {
        "providers": [
            {
                **p.model_dump(exclude={"key_ref"}),
                "has_key": connected(p),
                "original": original_connection(policy, p),
                "recipient": p.recipient,
            }
            for p in chat.providers
        ],
        "default": chat.default,
        "answer_limit": (chat.limits or options_for(policy)).answer_max_tokens,
        "revision": revision(policy),
        "cloud": policy.permissions_default.cloud_processing,
        "web": chat.web,
        "notes": chat.notes,
        "calc": chat.calc,
    }


def _key(value: SecretStr) -> str:
    raw = value.get_secret_value().strip()
    if not raw.isascii() or not raw.isprintable() or not 1 <= len(raw) <= 4096:
        raise ChoiceError("密钥无效，请重新填写。")
    root = default_secrets_dir()
    if root.is_symlink():
        raise ChoiceError("请检查本机凭证目录。")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Unique immutable references keep pending requests bound to the previous credential.
    with tempfile.NamedTemporaryFile(
        mode="w", dir=root, prefix="siftark-model-", delete=False
    ) as f:
        os.chmod(f.name, 0o600)
        f.write(raw + "\n")
        f.flush()
        os.fsync(f.fileno())
        return f.name


def _check(policy, version):
    if version != revision(policy):
        raise ChoiceError("连接设置已更改，请刷新后重试。")


def _store(doc, data):
    try:
        chat = ChatCatalog.model_validate(data)
    except ValidationError:
        raise ChoiceError("模型 ID 已存在或配置不完整，请检查后保存。") from None
    doc["chat"] = chat.model_dump()
    return chat


def save_provider(
    service,
    version: str,
    pid: str,
    name: Label,
    url: str,
    key: SecretStr,
    enabled: bool,
    unbind: bool,
    allow_local_http: bool = False,
) -> dict:
    try:
        url = endpoint(url.strip(), allow_local_http=allow_local_http)
        is_local = allow_local_http and is_loopback_http_url(url)
        if not is_local and literal_is_internal(urlsplit(url).hostname or ""):
            raise ValueError
    except ValueError:
        if allow_local_http:
            raise ChoiceError(
                "仅允许本机回环 HTTP（127.0.0.1 / localhost / ::1）或公网 HTTPS 地址，"
                "禁止局域网与元地址。"
            ) from None
        raise ChoiceError("请使用公网 HTTPS 地址，省略账号、查询参数和片段。") from None
    with edit_policy(service) as doc:
        policy = service.policy
        _check(policy, version)
        chat = catalog(policy)
        current = next((p for p in chat.providers if p.id == pid), None)
        if pid and not current:
            raise ChoiceError("供应商已变更，请刷新。")
        if any(p.name == name and p.id != pid for p in chat.providers):
            raise ChoiceError("已有同名供应商，请换一个名称。")
        ref = current.key_ref if current and current.url == url and not unbind else ""
        p = Provider(
            id=pid or new_ulid(),
            url=url,
            name=name,
            enabled=enabled,
            allow_local_http=allow_local_http,
            key_ref=ref,
            models=current.models if current else [],
        )
        if key.get_secret_value().strip():
            if unbind:
                raise ChoiceError("请取消解除绑定后再保存新密钥。")
            if not current and len(chat.providers) >= 50:
                raise ChoiceError("已达到 50 个供应商上限。")
            p = p.model_copy(update={"key_ref": _key(key)})
        data = chat.model_dump()
        data["providers"] = [p if row.id == pid else row for row in chat.providers]
        if not current:
            data["providers"].append(p)
        _store(doc, data)
    message = "连接已保存。" if connected(p) else "未绑定密钥。请在此连接中填写密钥。"
    return {"provider": p.id, "message": message}


def save_model(service, version: str, pid: str, mid: str, spec: ModelSpec) -> dict:
    with edit_policy(service) as doc:
        _check(service.policy, version)
        chat = catalog(service.policy)
        p = next((p for p in chat.providers if p.id == pid), None)
        if not p or (mid and not any(m.id == mid for m in p.models)):
            raise ChoiceError("连接或模型已变更，请刷新。")
        if any(m.id != mid and m.model == spec.model for m in p.models):
            raise ChoiceError("该供应商已配置这个模型 ID。")
        model = Model(id=mid or new_ulid(), **spec.model_dump())
        data = chat.model_dump()
        entry = next(item for item in data["providers"] if item["id"] == pid)
        entry["models"] = [model if m.id == mid else m for m in p.models]
        if not mid:
            entry["models"].append(model)
        if not chat.default and model.enabled and model.tools:
            data["default"] = model.id
        _store(doc, data)
    message = "模型已保存。"
    if not service.policy.permissions_default.cloud_processing:
        message += "开启「Agent 权限」中的云端处理后即可提问。"
    return {"message": message, "provider": pid}


def select_default(service, version: str, mid: str, background: bool) -> dict:
    with edit_policy(service) as doc:
        policy = service.policy
        _check(policy, version)
        chat = catalog(policy)
        p, m = chat.select(mid)
        if not (p.enabled and connected(p) and m.enabled and m.tools):
            raise ChoiceError("请先启用连接、绑定密钥并确认模型支持工具调用。")
        data = chat.model_dump()
        if background:
            cfg = configured(policy, p, m)
            doc["llm"] = {**asdict(cfg), "options": cfg.options.model_dump()}
            data["limits"] = None
        else:
            data["default"] = mid
        _store(doc, data)
    return {"message": "已设为后台整理模型。" if background else "新对话将使用此模型。"}


def save_rules(service, version: str, cloud: bool, web: bool, notes: bool, calc: bool) -> dict:
    with edit_policy(service) as doc:
        _check(service.policy, version)
        doc["permissions_default"]["cloud_processing"] = cloud
        _store(
            doc, {**catalog(service.policy).model_dump(), "web": web, "notes": notes, "calc": calc}
        )
    return {"message": "权限已更新。本次授权不会延续到下一问。"}


def test_connection(service, version: str, mid: str, confirmed: bool) -> dict:
    if not confirmed:
        raise ChoiceError("请先确认发送一次测试请求。")
    policy = service.policy
    _check(policy, version)
    p, m = catalog(policy).select(mid)
    if not p.enabled or not m.enabled or not connected(p):
        raise ChoiceError("请先启用供应商和模型，检查密钥。")
    target = replace(policy, llm=configured(policy, p, m))
    # The only approved input is a constant, never a library question or history.
    probe = (
        [
            {
                "type": "function",
                "function": {
                    "name": "ping",
                    "description": "Confirm connectivity.",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]
        if m.tools
        else []
    )
    try:
        provider = DeepSeekLlmProvider(target, transport=service.transport)
        service.bind_llm_usage(provider, purpose="chat")
        with permission_scope(
            PolicyEngine(target).effective_permissions({"cloud_processing": True})
        ):
            effort = m.levels[0]
            result = provider.agent_complete(
                [{"role": "user", "content": "Call ping once." if probe else "Reply OK."}],
                tools=probe,
                timeout_s=20,
                max_tokens=min(512, m.output),
                thinking_mode=effort != "off",
                effort=effort,
                on_request=lambda: _check(service.policy, version),
            )
        message = result["choices"][0]["message"]
        if probe:
            if not any(t["function"]["name"] == "ping" for t in message.get("tool_calls") or []):
                raise ChoiceError("接口已响应，但没有返回测试工具调用。请检查模型能力。")
        elif not message.get("content"):
            raise ChoiceError("接口已响应，但没有返回文本。")
    except LlmError as exc:
        raise ChoiceError(
            {
                "key_invalid": "密钥无效或无权使用该模型。",
                "model_unavailable": "未找到模型或接口。",
                "endpoint_forbidden": "请检查公网 HTTPS 地址。",
                "timeout": "请求超时，请检查网络。",
                "key_missing": "请重新绑定密钥。",
            }.get(exc.category, "测试未通过，请检查模型 ID 和接口格式。")
        ) from None
    except (OSError, NetworkForbidden, IndexError, KeyError, TypeError, AttributeError):
        raise ChoiceError("测试失败，请核对接口地址、网络或响应格式。") from None
    return {"message": "连接成功，已收到测试工具调用。" if probe else "连接成功，已收到文本。"}
