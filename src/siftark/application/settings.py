"""Serialized policy edits shared by the existing and native clients."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from siftark.i18n import tr
from siftark.policy import load_policy
from siftark.policy.llm_options import LlmOptions
from siftark.service import ClipService


class StaleSettings(Exception):
    """A running client must not overwrite changes made by a different client."""


@contextmanager
def edit_policy(service: ClipService) -> Iterator[dict]:
    # A lock on policy.json itself would move to the old inode after replacement.
    path = service.cfg.policy_path
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise StaleSettings(
                tr(
                    "另一处正在保存设置，请稍后重试。",
                    "Settings are being saved elsewhere. Try again shortly.",
                )
            ) from exc
        if path.is_symlink():
            raise StaleSettings(
                tr(
                    "无法通过符号链接修改资料库设置。",
                    "Refusing to modify library settings through a symlink.",
                )
            )
        raw = path.read_bytes()
        if load_policy(path) != service.policy:
            raise StaleSettings(
                tr(
                    "资料库设置已更改，请重新打开客户端，核对后再保存。",
                    "Library settings changed externally. Reopen and review before saving.",
                )
            )
        doc = json.loads(raw)
        yield doc
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".policy.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(doc, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            updated = load_policy(temp)
            if path.read_bytes() != raw:
                raise StaleSettings(
                    tr(
                        "资料库设置已更改，请重新打开客户端，核对后再保存。",
                        "Library settings changed externally. Reopen and review before saving.",
                    )
                )
            updated_bytes = Path(temp).read_bytes()
            os.replace(temp, path)
            service.policy = updated
            service._policy_disk_sig = (
                len(updated_bytes),
                hashlib.sha256(updated_bytes).hexdigest(),
            )
        except BaseException:
            Path(temp).unlink(missing_ok=True)
            raise
    finally:
        os.close(directory)


def model_status(service: ClipService) -> dict | None:
    """The desktop receives a destination host and key presence, never a key reference."""
    from siftark.policy.secrets import secret_is_available
    from siftark.summarize.llm import is_local_loopback_llm, is_loopback_llm_url

    llm = service.policy.llm
    if not llm:
        chat = service.policy.chat
        if not chat or not chat.default:
            return None
        p, _ = chat.select(chat.default)
        is_local = bool(p.allow_local_http and is_loopback_llm_url(p.url))
        return {
            "host": urlsplit(p.url).hostname,
            "has_key": (is_local and not p.key_ref) or secret_is_available(p.key_ref),
            "allowed": is_local or service.policy.permissions_default.cloud_processing,
            "limits": (chat.limits or LlmOptions()).model_dump(
                include={"max_model_calls", "max_tool_calls", "request_timeout_s"}
            ),
        }
    is_local = is_local_loopback_llm(service.policy)
    return {
        "host": urlsplit(llm.base_url).hostname or "",
        "has_key": (is_local and not llm.key_ref) or secret_is_available(llm.key_ref),
        "allowed": is_local or service.policy.permissions_default.cloud_processing,
        "limits": llm.options.model_dump(
            include={"max_model_calls", "max_tool_calls", "request_timeout_s"}
        ),
    }


def set_working_limits(
    service: ClipService, *, max_model_calls: int, max_tool_calls: int, request_timeout_s: int
) -> None:
    llm = service.policy.llm
    if not llm:
        chat = service.policy.chat
        if not chat or not chat.default:
            raise StaleSettings(
                tr(
                    "请先在供应商与模型中配置连接。",
                    "Configure a provider and default model first.",
                )
            )
        limits = LlmOptions(
            max_model_calls=max_model_calls,
            max_tool_calls=max_tool_calls,
            request_timeout_s=request_timeout_s,
        )
        with edit_policy(service) as doc:
            doc["chat"]["limits"] = limits.model_dump()
        return
    options = LlmOptions.model_validate(
        {
            **llm.options.model_dump(),
            "max_model_calls": max_model_calls,
            "max_tool_calls": max_tool_calls,
            "request_timeout_s": request_timeout_s,
        }
    )
    with edit_policy(service) as doc:
        doc["llm"].setdefault("options", {}).update(
            max_model_calls=options.max_model_calls,
            max_tool_calls=options.max_tool_calls,
            request_timeout_s=options.request_timeout_s,
        )
