"""导出脱敏器（R03-T21，契约 §6 硬性条款）：串级清理 + 泄漏扫描。

两级防线：

1. :func:`redact_string` / :func:`redact_object`——输出**前**的串级清理：
   ``~`` 开头的绝对路径（``~/.secrets/…``、``~/Workspace/…``）与库根
   绝对路径 → ``<library_root>/...`` 占位；凭证形状（长 token /
   ``Authorization`` / cookie 字段名 / Bearer / JWT / 签名查询参数）→
   ``<redacted>``。build_bundle 对每一条入库字符串过本清理，bundle JSON
   与 markdown 同源自此干净；
2. :func:`find_leaks` / :func:`assert_no_leaks`——输出**后**的扫描断言：
   对全 bundle（序列化文本）与 markdown 双重扫描，命中即报（描述只含
   命中类别与模式，不含命中原文——原文可能就是凭证本身）。

凭证形状沿用 ``objects/manifest.py`` 的 MANIFEST_FORBIDDEN_PATTERNS 全集
（宁严勿松：正文里出现 ``token=``/``__biz=`` 等形状一律脱敏——误杀只损
显示保真，漏放即凭证外泄）再补导出面新增形态（cookie 赋值、JWT 头、
Bearer 尾串）。**本模块绝不读取 ~/.secrets**——只做文本形状匹配，零
凭证接触。
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from siftark.objects.manifest import MANIFEST_FORBIDDEN_PATTERNS, bounded_unquote_layers

__all__ = [
    "API_SECRET_RE",
    "CREDENTIAL_ASSIGNMENT_RE",
    "CREDENTIAL_HEADER_RE",
    "EXPORT_CREDENTIAL_PATTERNS",
    "LIBRARY_ROOT_PLACEHOLDER",
    "REDACTED_PLACEHOLDER",
    "all_credential_spans",
    "assert_no_leaks",
    "basic_auth_spans",
    "encoded_credential_spans",
    "find_leaks",
    "has_encoded_credentials",
    "redact_credentials",
    "redact_object",
    "redact_string",
]

#: 库根/家目录绝对路径的统一占位（契约 §6：私密绝对路径不出现在导出）
LIBRARY_ROOT_PLACEHOLDER = "<library_root>/..."

#: 凭证形状命中后的统一占位
REDACTED_PLACEHOLDER = "<redacted>"

#: ``~`` 开头的家目录路径（不误伤 ~12ms / ~50% / ~~deprecated~~ 与 URL /~user/ 路径）
_TILDE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_~])~[/\\][^\s'\"<>()\[\]]*"
    r"|(?<![A-Za-z0-9_~/\\])~[A-Za-z0-9._-]+[/\\][^\s'\"<>()\[\]]*"
)

#: 本地 /Users/<user>/... 与 /home/<user>/... 绝对路径（库根之外同样脱敏）
_HOME_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])/(?:Users|home)/[A-Za-z0-9._-]+/[^\s'\"<>()\[\],;，。；！？、]*"
)

#: Header-shaped secrets redacted in full (ASCII left boundary covers CJK-adjacent headers).
_CREDENTIAL_HEADER_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:set-cookie|cookie|authorization)\s*:\s*[^\r\n]+", re.IGNORECASE
)
CREDENTIAL_HEADER_RE = _CREDENTIAL_HEADER_RE

#: Shared unquoted credential value class used by both plaintext and percent-encoded assignments.
_UNQUOTED_CRED_VAL = r"[^\s,;<>&\"'，。；！？、]+"

#: Key=value / key:value / JSON "key": "value" credential assignments (key and value redacted).
_CREDENTIAL_ASSIGNMENT_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])(?:token|cookie|passwd|signature)|"
    r"(?:authorization|api[-_]?key|access[-_]?key|access[-_]?token|refresh[-_]?token|"
    r"xsec_token|sessdata|pass_ticket|__biz|chksm|session[-_]?id|apikey|password|"
    r"secret|private[-_]?key))(?:\"|'|\\\"|\\')?\s*[:=]\s*(?:(?:bearer|basic)\s+)?"
    rf"(?:\\\"(?:\\.|[^\"\\])*\\\"|\\'(?:\\.|[^'\\])*\\'|"
    rf"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|{_UNQUOTED_CRED_VAL})"
    r"|(?<![A-Za-z0-9_])sig\s*=\s*[^\s,;<>&\"'，。；！？、]{8,}",
    re.IGNORECASE,
)
CREDENTIAL_ASSIGNMENT_RE = _CREDENTIAL_ASSIGNMENT_RE

#: Bare provider API secret tokens (strict case for short prefixes avoids prose false positives).
API_SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"(?i:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_-]{20,})"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9_])"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|xox[baprs]-[0-9A-Za-z-]{10,}"
    r"|github_pat_[0-9A-Za-z_]{20,}"
    r"|hf_[A-Za-z0-9]{20,}"
    r")"
)

#: PEM private key blocks (matched across lines so key bodies are redacted completely).
_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----)?"
)

#: Standalone HTTP Basic candidate (strict Base64 alphabet preserves sentence punctuation).
_BASIC_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?i:basic)\s+([A-Za-z0-9+/_-]{4,}={0,2})(?![A-Za-z0-9+/_=-])"
)
_BASIC_STRICT_B64_RE = re.compile(r"[A-Za-z0-9+/_-]{4,}={0,2}")

#: Long standalone HTTP Basic credentials (case-sensitive body check avoids plain English words).
_BASIC_AUTH_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?i:basic)\s+"
    r"(?=[A-Za-z0-9+/_-]{12,}={0,2}(?![A-Za-z0-9+/_=-]))"
    r"(?:(?=[A-Za-z0-9+/_=-]*[0-9+/=])|(?=[A-Za-z0-9+/_]+[A-Z])(?=[A-Za-z0-9+/_]*[a-z]))"
    r"[A-Za-z0-9+/_-]{12,}={0,2}(?![A-Za-z0-9+/_=-])"
)

#: 导出面新增的凭证形状（manifest 全集之外）：cookie 赋值、JWT、Bearer/Basic 尾串、裸 API 凭证、PEM
_EXTRA_PATTERNS: tuple[re.Pattern[str], ...] = (
    *(
        re.compile(p, re.IGNORECASE)
        for p in (
            r"(?<![A-Za-z0-9_])cookie\s*[=:]\s*\S{4,}",
            r"(?<![A-Za-z0-9_])(?-i:eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,})",
            r"(?<![A-Za-z0-9_])bearer\s+[A-Za-z0-9._+/=~-]{16,}",
        )
    ),
    _BASIC_AUTH_RE,
    API_SECRET_RE,
    _PEM_PRIVATE_KEY_RE,
)

#: Percent-encoded parameter/token spans (assignment + auth scheme first, then generic token).
_ENC_TOK_CHAR = r"[A-Za-z0-9_.~%+/=:@!$*|`-]"
_ENC_KEY_UNIT = r"(?:[A-Za-z0-9_.~+-]|%(?!3[adAD]|253[adAD])[0-9A-Fa-f]{2})"
_ENC_SEP = r"(?:=|(?!://):|%3[adAD]|%253[adAD])"
_ENC_QUOTED_VAL = (
    r"(?:\\\"(?:\\.|[^\"\\])*\\\"|\\'(?:\\.|[^'\\])*\\'|"
    r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')"
)
_ENC_UNQUOTED_VAL = _UNQUOTED_CRED_VAL
_ENC_ASSIGN_VAL = (
    rf"(?:(?:%20|%09)*(?:bearer|basic)(?:\s|%20|%09)+)?"
    rf"(?:{_ENC_QUOTED_VAL}|{_ENC_UNQUOTED_VAL})"
)
_ENC_HEADER_KEY_RE = re.compile(
    r"^(?:set-cookie|cookie|authorization)\s*:\s*",
    re.IGNORECASE,
)
_ENC_TRAILING_SCHEME_RE = re.compile(r"(?<![A-Za-z0-9_])(?:bearer|basic)$", re.IGNORECASE)
_ENC_SCHEME_TAIL_RE = re.compile(rf"\s+(?:{_ENC_QUOTED_VAL}|{_ENC_UNQUOTED_VAL})")
_ENCODED_CRED_TOKEN_RE = re.compile(
    rf"(?:^|(?<!{_ENC_TOK_CHAR}))("
    rf"{_ENC_KEY_UNIT}+\s*{_ENC_SEP}\s*{_ENC_ASSIGN_VAL}"
    rf"|(?:bearer|basic)\s+{_ENC_TOK_CHAR}*%[0-9A-Fa-f]{{2}}{_ENC_TOK_CHAR}*"
    rf"|{_ENC_TOK_CHAR}*%[0-9A-Fa-f]{{2}}{_ENC_TOK_CHAR}*"
    r")",
    re.IGNORECASE,
)

#: URL userinfo (e.g. ``https://user:pass@``, ``ftp://``, ``postgres://``) without ``/@handle``.
_URL_USERINFO_RE = re.compile(
    r"(?<![A-Za-z0-9+.-])([A-Za-z][A-Za-z0-9+.-]*://)[^/\s?#\"<>\\{}]+@",
    re.IGNORECASE,
)

#: 凭证形状全集（manifest 禁式 + 导出面新增）
EXPORT_CREDENTIAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    *MANIFEST_FORBIDDEN_PATTERNS,
    *_EXTRA_PATTERNS,
)


def _is_valid_short_basic_token(token: str) -> bool:
    """Validate RFC 7617 Base64 ``user:pass`` tokens without rejecting Title-Case Base64."""
    if not _BASIC_STRICT_B64_RE.fullmatch(token):
        return False
    rem = len(token) % 4
    if rem == 1 or (rem in (2, 3) and "=" in token):
        return False
    padded = token + ("=" * (-len(token) % 4))
    normalized = padded.replace("-", "+").replace("_", "/")
    try:
        raw = base64.b64decode(normalized, validate=True)
        decoded = raw.decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return False
    if ":" not in decoded or not all(ch >= " " and ch != "\x7f" for ch in decoded):
        return False
    user, _, password = decoded.partition(":")
    return bool(user) and bool(password)


def basic_auth_spans(text: str) -> list[tuple[int, int]]:
    """Return ``(start, end)`` spans of standalone HTTP Basic credentials (short or long)."""
    if not isinstance(text, str) or "basic" not in text.lower():
        return []
    spans: list[tuple[int, int]] = []
    for match in _BASIC_CANDIDATE_RE.finditer(text):
        full = match.group(0)
        token = match.group(1)
        if _BASIC_AUTH_RE.fullmatch(full) or _is_valid_short_basic_token(token):
            spans.append((match.start(), match.end()))
    return spans


def _has_credential_shape(text: str) -> bool:
    return bool(
        _CREDENTIAL_HEADER_RE.search(text)
        or _CREDENTIAL_ASSIGNMENT_RE.search(text)
        or _URL_USERINFO_RE.search(text)
        or basic_auth_spans(text)
        or any(pattern.search(text) for pattern in EXPORT_CREDENTIAL_PATTERNS)
    )


def encoded_credential_spans(text: str) -> list[tuple[int, int]]:
    """Return ``(start, end)`` spans of percent-encoded credentials in ``text``."""
    if not isinstance(text, str) or "%" not in text:
        return []
    spans: list[tuple[int, int]] = []
    pos = 0
    n = len(text)
    while pos < n:
        match = _ENCODED_CRED_TOKEN_RE.search(text, pos)
        if match is None:
            break
        start, end = match.start(1), match.end(1)
        raw = match.group(1)
        if "%" not in raw:
            ws_pos = next((i for i, ch in enumerate(raw) if ch.isspace()), None)
            pos = start + ws_pos + 1 if ws_pos is not None else max(end, start + 1)
            continue
        layers = bounded_unquote_layers(raw)
        if any(_has_credential_shape(layer) for layer in layers):
            deepest = layers[-1] if layers else raw
            # Preserve trailing sentence '.' after a standalone encoded Basic credential.
            if (
                raw.endswith(".")
                and not _CREDENTIAL_HEADER_RE.search(deepest)
                and not _CREDENTIAL_ASSIGNMENT_RE.search(deepest)
                and basic_auth_spans(deepest)
            ):
                trimmed_raw = raw.rstrip(".")
                trimmed_layers = bounded_unquote_layers(trimmed_raw)
                if trimmed_raw and any(basic_auth_spans(layer) for layer in trimmed_layers):
                    end -= len(raw) - len(trimmed_raw)
            if _ENC_TRAILING_SCHEME_RE.search(deepest):
                tail = _ENC_SCHEME_TAIL_RE.match(text, end)
                if tail is not None:
                    end = tail.end()
            if any(_ENC_HEADER_KEY_RE.match(layer) for layer in layers):
                nl = text.find("\n", end)
                cr = text.find("\r", end)
                line_end = n
                if nl != -1:
                    line_end = min(line_end, nl)
                if cr != -1:
                    line_end = min(line_end, cr)
                end = max(end, line_end)
            spans.append((start, end))
            pos = end
        else:
            ws_pos = next((i for i, ch in enumerate(raw) if ch.isspace()), None)
            pos = start + ws_pos + 1 if ws_pos is not None else max(end, start + 1)
    return spans


def has_encoded_credentials(text: str) -> bool:
    """Detect percent-encoded credentials across bounded iterative unquote passes."""
    return bool(encoded_credential_spans(text))


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not spans:
        return []
    ordered = sorted(spans, key=lambda item: (item[0], -item[1]))
    merged: list[tuple[int, int]] = []
    for start, end in ordered:
        if end <= start:
            continue
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def all_credential_spans(text: str, *, include_url_userinfo: bool = True) -> list[tuple[int, int]]:
    """Collect and merge all plaintext + percent-encoded credential spans on unmodified ``text``."""
    if not isinstance(text, str) or not text:
        return []
    spans: list[tuple[int, int]] = []
    if include_url_userinfo:
        spans.extend((m.start(), m.end()) for m in _URL_USERINFO_RE.finditer(text))
    spans.extend((m.start(), m.end()) for m in _CREDENTIAL_HEADER_RE.finditer(text))
    spans.extend((m.start(), m.end()) for m in _CREDENTIAL_ASSIGNMENT_RE.finditer(text))
    spans.extend(basic_auth_spans(text))
    for pattern in EXPORT_CREDENTIAL_PATTERNS:
        spans.extend((m.start(), m.end()) for m in pattern.finditer(text))
    spans.extend(encoded_credential_spans(text))
    return _merge_spans(spans)


def redact_credentials(value: str) -> str:
    """Redact plaintext and percent-encoded credential shapes in one merged-span pass."""
    if not isinstance(value, str) or not value:
        return value
    spans = all_credential_spans(value, include_url_userinfo=True)
    if not spans:
        return value
    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        if start > cursor:
            parts.append(value[cursor:start])
        parts.append(REDACTED_PLACEHOLDER)
        cursor = end
    if cursor < len(value):
        parts.append(value[cursor:])
    return "".join(parts)


def _library_root_variants(library_root: str | Path | None) -> tuple[str, ...]:
    """库根的可扫描文本形态（原样 + resolve 后；None → 空元组）。"""
    if library_root is None:
        return ()
    root = Path(library_root)
    variants = {str(root)}
    with contextlib.suppress(OSError):
        variants.add(str(root.resolve()))
    return tuple(sorted(variants, key=len, reverse=True))


def redact_string(value: str, library_root: str | Path | None = None) -> str:
    """单串清理：先对原文一次性合并脱敏全部明文/编码凭证与 userinfo，再占位路径。

    先于路径占位脱敏完整凭证可避免 ``~`` 路径规则改写密码或 Cookie 头中的字段，
    同时保证复合编码头（如 ``Cookie%3A session_id=...; extra=...``）在首项被替换前整行识别。
    幂等：对已清理串重复执行结果不变（占位串不匹配任何模式）。非字符串原样返回。
    """
    if not isinstance(value, str) or not value:
        return value
    text = redact_credentials(value)
    for variant in _library_root_variants(library_root):
        if len(variant) > 1:  # 单字符根（如 "/"）会把全部路径打成占位，跳过
            text = text.replace(variant, LIBRARY_ROOT_PLACEHOLDER)
    text = _TILDE_PATH_RE.sub(LIBRARY_ROOT_PLACEHOLDER, text)
    text = _HOME_PATH_RE.sub(LIBRARY_ROOT_PLACEHOLDER, text)
    return text


def redact_object(obj: Any, library_root: str | Path | None = None) -> Any:
    """递归对象清理：所有 str 键值叶子过 :func:`redact_string`，结构原样。"""
    if isinstance(obj, str):
        return redact_string(obj, library_root)
    if isinstance(obj, Mapping):
        return {
            redact_object(key, library_root): redact_object(value, library_root)
            for key, value in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return [redact_object(item, library_root) for item in obj]
    return obj


def _as_scan_text(obj_or_text: Any) -> str:
    if isinstance(obj_or_text, str):
        return obj_or_text
    try:
        return json.dumps(obj_or_text, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(obj_or_text)


def find_leaks(obj_or_text: Any, library_root: str | Path | None = None) -> list[str]:
    """泄漏扫描：命中 → 描述清单（空列表 = 干净）。

    输入可以是任意对象（序列化为 JSON 文本后扫描——与导出落盘形态
    一致）或纯文本。描述只含**类别名与模式**（不回显命中原文），供
    测试锁与 build 期断言使用。
    """
    text = _as_scan_text(obj_or_text)
    hits: list[str] = []
    if _TILDE_PATH_RE.search(text):
        hits.append("tilde-path: '~' 开头的绝对路径未被占位")
    if _HOME_PATH_RE.search(text):
        hits.append("home-path: 本地家目录绝对路径未被占位")
    for variant in _library_root_variants(library_root):
        if len(variant) > 1 and variant in text:
            hits.append("library-root-path: 库根绝对路径未被占位")
            break
    for pattern in EXPORT_CREDENTIAL_PATTERNS:
        if pattern.search(text):
            hits.append(f"credential-shape: 凭证形状命中（pattern={pattern.pattern!r}）")
    if basic_auth_spans(text):
        hits.append("credential-shape: Basic 凭证形状命中")
    if has_encoded_credentials(text):
        hits.append("credential-shape: 编码凭证形状命中")
    return hits


def assert_no_leaks(obj_or_text: Any, library_root: str | Path | None = None) -> None:
    """输出前断言（build/render 内部调用；命中 → ValueError，消息零泄漏原文）。"""
    hits = find_leaks(obj_or_text, library_root)
    if hits:
        shown = "; ".join(hits[:4])
        more = f"; (+{len(hits) - 4} more)" if len(hits) > 4 else ""
        msg = f"导出内容泄漏扫描未通过（内容已拦截，原文不回显）: {shown}{more}"
        raise ValueError(msg)
