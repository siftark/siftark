"""Management of native model connections. Secrets never make a round trip."""

from __future__ import annotations

import json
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
from siftark.i18n import tr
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
)
from siftark.policy.llm_options import options_for
from siftark.policy.network import literal_is_internal
from siftark.policy.secrets import (
    ALLOWED_ENV_SECRETS,
    SecretRefError,
    secret_is_available,
    write_secret,
)
from siftark.summarize.llm import DeepSeekLlmProvider, LlmError, is_loopback_llm_url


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
        raise ChoiceError(
            tr("密钥无效，请重新填写。", "Invalid API key. Please enter a valid key.")
        )
    root = default_secrets_dir()
    if root.is_symlink():
        raise ChoiceError(tr("请检查本机凭证目录。", "Please check the local secrets directory."))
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
        raise ChoiceError(
            tr(
                "连接设置已更改，请刷新后重试。",
                "Connection settings changed. Refresh and try again.",
            )
        )


def _store(doc, data):
    try:
        chat = ChatCatalog.model_validate(data)
    except ValidationError:
        raise ChoiceError(
            tr(
                "模型 ID 已存在或配置不完整，请检查后保存。",
                "Model ID already exists or configuration is incomplete. Check and save again.",
            )
        ) from None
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
        is_local = allow_local_http and is_loopback_llm_url(url)
        if not is_local and literal_is_internal(urlsplit(url).hostname or ""):
            raise ValueError
    except ValueError:
        if allow_local_http:
            raise ChoiceError(
                tr(
                    "仅允许本机回环 HTTP/HTTPS（127.0.0.1 / localhost / ::1）或公网 HTTPS 地址，"
                    "禁止局域网与元地址。",
                    "Only loopback HTTP/HTTPS (127.0.0.1 / localhost / ::1) or public HTTPS URLs "
                    "are allowed; LAN and metadata addresses are blocked.",
                )
            ) from None
        raise ChoiceError(
            tr(
                "请使用公网 HTTPS 地址，省略账号、查询参数和片段。",
                "Use a public HTTPS URL without credentials, query parameters, or fragments.",
            )
        ) from None
    with edit_policy(service) as doc:
        policy = service.policy
        _check(policy, version)
        chat = catalog(policy)
        current = next((p for p in chat.providers if p.id == pid), None)
        if pid and not current:
            raise ChoiceError(tr("供应商已变更，请刷新。", "Provider changed. Please refresh."))
        if any(p.name == name and p.id != pid for p in chat.providers):
            raise ChoiceError(
                tr("已有同名供应商，请换一个名称。", "A provider with this name already exists.")
            )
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
                raise ChoiceError(
                    tr(
                        "请取消解除绑定后再保存新密钥。",
                        "Clear the unbind option before saving a new API key.",
                    )
                )
            if not current and len(chat.providers) >= 50:
                raise ChoiceError(
                    tr("已达到 50 个供应商上限。", "Maximum limit of 50 providers reached.")
                )
            p = p.model_copy(update={"key_ref": _key(key)})
        data = chat.model_dump()
        data["providers"] = [p if row.id == pid else row for row in chat.providers]
        if not current:
            data["providers"].append(p)
        _store(doc, data)
    message = (
        tr("连接已保存。", "Connection saved.")
        if connected(p)
        else tr(
            "未绑定密钥。请在此连接中填写密钥。",
            "No API key bound. Enter an API key for this connection.",
        )
    )
    return {"provider": p.id, "message": message}


def save_model(service, version: str, pid: str, mid: str, spec: ModelSpec) -> dict:
    with edit_policy(service) as doc:
        _check(service.policy, version)
        chat = catalog(service.policy)
        p = next((p for p in chat.providers if p.id == pid), None)
        if not p or (mid and not any(m.id == mid for m in p.models)):
            raise ChoiceError(
                tr("连接或模型已变更，请刷新。", "Provider or model changed. Please refresh.")
            )
        if any(m.id != mid and m.model == spec.model for m in p.models):
            raise ChoiceError(
                tr("该供应商已配置这个模型 ID。", "This model ID already exists for this provider.")
            )
        model = Model(id=mid or new_ulid(), **spec.model_dump())
        data = chat.model_dump()
        entry = next(item for item in data["providers"] if item["id"] == pid)
        entry["models"] = [model if m.id == mid else m for m in p.models]
        if not mid:
            entry["models"].append(model)
        if not chat.default and model.enabled and model.tools:
            data["default"] = model.id
        _store(doc, data)
    message = tr("模型已保存。", "Model saved.")
    is_local = p.allow_local_http and is_loopback_llm_url(p.url)
    if not is_local and not service.policy.permissions_default.cloud_processing:
        message += tr(
            "开启「Agent 权限」中的云端处理后即可提问。",
            " Enable cloud processing in Agent Permissions to start asking questions.",
        )
    return {"message": message, "provider": pid}


def delete_provider(service, version: str, pid: str) -> dict:
    """Remove a saved provider and its models; clears default/llm only when matching."""
    with edit_policy(service) as doc:
        policy = service.policy
        _check(policy, version)
        chat = catalog(policy)
        target = next((p for p in chat.providers if p.id == pid), None)
        if target is None:
            raise ChoiceError(
                tr(
                    "供应商不存在或已移除，请刷新。",
                    "Provider not found or already removed. Refresh.",
                )
            )
        removed_mids = {m.id for m in target.models}
        data = chat.model_dump()
        data["providers"] = [p.model_dump() for p in chat.providers if p.id != pid]
        if data["default"] in removed_mids:
            data["default"] = ""
        llm = policy.llm
        if llm is not None and (
            original_connection(policy, target)
            or (
                llm.base_url.rstrip("/") == target.url.rstrip("/")
                and llm.key_ref == target.key_ref
            )
        ):
            doc.pop("llm", None)
        _store(doc, data)
    return {
        "deleted": pid,
        "default": data["default"],
        "message": tr("供应商已删除。", "Provider deleted."),
    }


def delete_model(service, version: str, pid: str, mid: str) -> dict:
    """Remove a saved model from a provider; clears default/llm only when matching."""
    with edit_policy(service) as doc:
        policy = service.policy
        _check(policy, version)
        chat = catalog(policy)
        target_p = next((p for p in chat.providers if p.id == pid), None)
        if target_p is None:
            raise ChoiceError(
                tr(
                    "供应商不存在或已移除，请刷新。",
                    "Provider not found or already removed. Refresh.",
                )
            )
        target_m = next((m for m in target_p.models if m.id == mid), None)
        if target_m is None:
            raise ChoiceError(
                tr(
                    "模型不存在或已移除，请刷新。",
                    "Model not found or already removed. Refresh.",
                )
            )
        data = chat.model_dump()
        entry = next(item for item in data["providers"] if item["id"] == pid)
        entry["models"] = [m.model_dump() for m in target_p.models if m.id != mid]
        if data["default"] == mid:
            data["default"] = ""
        llm = policy.llm
        if (
            llm is not None
            and llm.base_url.rstrip("/") == target_p.url.rstrip("/")
            and llm.model == target_m.model
            and llm.key_ref == target_p.key_ref
        ):
            doc.pop("llm", None)
        _store(doc, data)
    return {
        "deleted": mid,
        "provider": pid,
        "default": data["default"],
        "message": tr("模型已删除。", "Model deleted."),
    }


def save_model_price(
    service,
    *,
    provider: str,
    model: str,
    currency: str,
    input_per_million: str | None,
    output_per_million: str | None,
    cache_per_million: str | None,
) -> dict:
    """Persist per-million-token pricing for usage reporting."""
    from siftark.usage.report import save_price

    with service.catalog_connection() as conn:
        save_price(
            conn,
            provider=provider,
            model=model,
            currency=currency,
            input_per_million=input_per_million,
            output_per_million=output_per_million,
            cache_per_million=cache_per_million,
        )
    return {
        "ok": True,
        "provider": provider,
        "model": model,
        "currency": currency,
        "message": tr("模型单价已保存。", "Model pricing saved."),
    }


_SEARCH_PROVIDERS = frozenset({"", "tavily", "brave", "searxng"})


def _search_config_path(service):
    return service.cfg.policy_path.parent / "search.json"


def load_search_settings(service) -> dict:
    """Read saved search provider settings without ever returning secret values."""
    path = _search_config_path(service)
    raw: dict = {}
    if not path.is_symlink() and path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
        except (OSError, ValueError):
            raw = {}
    provider = str(raw.get("provider") or "").strip().lower()
    if provider not in _SEARCH_PROVIDERS:
        provider = ""
    searxng_url = str(raw.get("searxng_url") or "").strip()
    key_ref = str(raw.get("key_ref") or "").strip()
    has_key = secret_is_available(key_ref) if key_ref else False
    key_source = (
        "env"
        if key_ref.startswith("env:")
        else "file"
        if key_ref
        else "none"
    )
    env_var = key_ref[4:].strip() if key_ref.startswith("env:") else ""
    env_configured = {
        name: bool(os.environ.get(name, "").strip())
        for name in ("TAVILY_API_KEY", "BRAVE_API_KEY", "SIFTARK_SEARCH_API_KEY")
    }
    env_configured["SIFTARK_SEARXNG_URL"] = bool(os.environ.get("SIFTARK_SEARXNG_URL", "").strip())
    return {
        "provider": provider,
        "searxng_url": searxng_url,
        "has_key": has_key,
        "key_source": key_source,
        "env_var": env_var,
        "env_configured": env_configured,
    }


def save_search_settings(
    service,
    *,
    provider: str = "",
    searxng_url: str = "",
    api_key: SecretStr | None = None,
    env_var: str = "",
    clear_key: bool = False,
) -> dict:
    """Save optional search provider configuration; secrets are stored as refs only."""
    cleaned_provider = provider.strip().lower()
    if cleaned_provider not in _SEARCH_PROVIDERS:
        raise ChoiceError(tr("不支持的搜索服务类型。", "Unsupported search provider."))
    cleaned_url = searxng_url.strip()
    cleaned_env = env_var.strip()
    raw_key = api_key.get_secret_value().strip() if api_key is not None else ""
    if raw_key and cleaned_env:
        raise ChoiceError(
            tr(
                "请二选一：填写密钥或指定环境变量名。",
                "Choose one: enter an API key or specify an environment variable.",
            )
        )
    if raw_key and clear_key:
        raise ChoiceError(
            tr(
                "请取消清除密钥后再填写新密钥。",
                "Uncheck Clear Key before entering a new API key.",
            )
        )
    if cleaned_provider == "searxng":
        if not cleaned_url:
            raise ChoiceError(tr("请填写 SearXNG 服务地址。", "Enter the SearXNG service URL."))
        try:
            normalized = endpoint(cleaned_url, allow_local_http=True)
            is_local = is_loopback_llm_url(normalized)
            if not is_local and literal_is_internal(urlsplit(normalized).hostname or ""):
                raise ValueError
            cleaned_url = normalized
        except ValueError:
            raise ChoiceError(
                tr(
                    "SearXNG 仅允许本机回环地址或公网 HTTPS 地址，禁止局域网与元地址。",
                    "SearXNG allows only loopback or public HTTPS URLs; LAN and metadata "
                    "addresses are blocked.",
                )
            ) from None
    else:
        cleaned_url = ""

    path = _search_config_path(service)
    if path.is_symlink() or path.parent.is_symlink():
        raise ChoiceError(
            tr(
                "无法通过符号链接保存搜索配置。",
                "Refusing to save search settings through a symlink.",
            )
        )
    existing: dict = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, ValueError):
            existing = {}

    key_ref = ""
    if cleaned_provider in ("tavily", "brave"):
        if raw_key:
            try:
                saved_path = write_secret(
                    f"siftark-search-{cleaned_provider}-{new_ulid()}.key", raw_key
                )
                key_ref = str(saved_path)
            except SecretRefError:
                raise ChoiceError(
                    tr(
                        "密钥格式无效或无法写入本机凭证目录。",
                        "Invalid API key format or unable to write to the local secrets directory.",
                    )
                ) from None
        elif cleaned_env:
            if cleaned_env not in ALLOWED_ENV_SECRETS:
                raise ChoiceError(
                    tr("该环境变量名不在允许清单内。", "This environment variable is not allowed.")
                )
            key_ref = f"env:{cleaned_env}"
        elif clear_key:
            key_ref = ""
        elif existing.get("provider") == cleaned_provider:
            key_ref = str(existing.get("key_ref") or "").strip()

    payload = {
        "provider": cleaned_provider,
        "searxng_url": cleaned_url,
        "key_ref": key_ref,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".search.", suffix=".tmp")
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return {
        **load_search_settings(service),
        "message": tr("搜索设置已保存。", "Search settings saved."),
    }


def select_default(service, version: str, mid: str, background: bool) -> dict:
    with edit_policy(service) as doc:
        policy = service.policy
        _check(policy, version)
        chat = catalog(policy)
        p, m = chat.select(mid)
        if not (p.enabled and connected(p) and m.enabled and m.tools):
            raise ChoiceError(
                tr(
                    "请先启用连接、绑定密钥并确认模型支持工具调用。",
                    "Enable the provider, bind a key, and verify that the model "
                    "supports tool calls.",
                )
            )
        data = chat.model_dump()
        if background:
            cfg = configured(policy, p, m)
            doc["llm"] = {**asdict(cfg), "options": cfg.options.model_dump()}
            data["limits"] = None
        else:
            data["default"] = mid
        _store(doc, data)
    return {
        "message": (
            tr("已设为后台整理模型。", "Set as background processing model.")
            if background
            else tr("新对话将使用此模型。", "New conversations will use this model.")
        )
    }


def save_rules(service, version: str, cloud: bool, web: bool, notes: bool, calc: bool) -> dict:
    with edit_policy(service) as doc:
        _check(service.policy, version)
        doc["permissions_default"]["cloud_processing"] = cloud
        _store(
            doc, {**catalog(service.policy).model_dump(), "web": web, "notes": notes, "calc": calc}
        )
    return {
        "message": tr(
            "权限已更新。本次授权不会延续到下一问。",
            "Permissions updated. One-time approvals do not carry over to the next question.",
        )
    }


def test_connection(service, version: str, mid: str, confirmed: bool) -> dict:
    if not confirmed:
        raise ChoiceError(
            tr("请先确认发送一次测试请求。", "Confirm sending a test request first.")
        )
    policy = service.policy
    _check(policy, version)
    p, m = catalog(policy).select(mid)
    if not p.enabled or not m.enabled or not connected(p):
        raise ChoiceError(
            tr(
                "请先启用供应商和模型，检查密钥。",
                "Enable the provider and model and check the API key first.",
            )
        )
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
                raise ChoiceError(
                    tr(
                        "接口已响应，但没有返回测试工具调用。请检查模型能力。",
                        "Endpoint responded but did not return the test tool call. "
                        "Check model capabilities.",
                    )
                )
        elif not message.get("content"):
            raise ChoiceError(
                tr("接口已响应，但没有返回文本。", "Endpoint responded without returning text.")
            )
    except LlmError as exc:
        raise ChoiceError(
            {
                "key_invalid": tr(
                    "密钥无效或无权使用该模型。", "Invalid API key or unauthorized for this model."
                ),
                "model_unavailable": tr("未找到模型或接口。", "Model or endpoint not found."),
                "endpoint_forbidden": tr("请检查公网 HTTPS 地址。", "Check the public HTTPS URL."),
                "timeout": tr("请求超时，请检查网络。", "Request timed out. Check your network."),
                "key_missing": tr("请重新绑定密钥。", "Please re-bind the API key."),
            }.get(
                exc.category,
                tr(
                    "测试未通过，请检查模型 ID 和接口格式。",
                    "Connection test failed. Check the model ID and API format.",
                ),
            )
        ) from None
    except (OSError, NetworkForbidden, IndexError, KeyError, TypeError, AttributeError):
        raise ChoiceError(
            tr(
                "测试失败，请核对接口地址、网络或响应格式。",
                "Connection test failed. Check the URL, network, or response format.",
            )
        ) from None
    return {
        "message": (
            tr(
                "连接成功，已收到测试工具调用。",
                "Connected successfully; received the test tool call.",
            )
            if probe
            else tr("连接成功，已收到文本。", "Connected successfully; received text response.")
        )
    }
