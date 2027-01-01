"""HTTP 200 ≠ 正文校验（铁律 6）：验证码页/登录墙/预览页识别为失败。

铁律原文语义：拿到 200 不代表拿到正文。验证码页、登录墙、付费预览页、
JS 渲染空壳都可能以 200 返回，把它们当正文抓取并总结 = 把失败包装成
成功，一律禁止。

判定原则（任务卡 P1-T7 原文）：**保守组合，宁可误报进人工也不放过
验证码页**。五类失败：

- ``captcha_page``：表单 + 验证关键词（验证码/verify/captcha/滑动验证/
  环境异常/访问异常）+ 正文文本量低于阈值；
- ``login_wall``：登录表单特征（password 输入框，或表单 action/id/class
  含 login/passport/signin 等提示）+ 正文文本量低于阈值；
- ``preview_page``：预览/试读关键词（试读/预览/开通会员/订阅后…解锁）+
  正文文本量低于阈值；
- ``empty_shell``：可见文本 < EMPTY_SHELL_TEXT_LIMIT 且无任何有内容的
  结构元素——JS 渲染需求场景（落 needs_client，走 P1-T10 快照管道）；
- ``too_short``：可见文本 < TOO_SHORT_TEXT_LIMIT（拿到了 200 但页面
  没有可归档的正文）。

全部阈值常量集中在模块顶部，可按实测调优；判定只看结构化特征
（表单/关键词/文本量），不做任何内容理解。
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass

import lxml.etree
import lxml.html

__all__ = [
    "CAPTCHA_KEYWORDS",
    "CAPTCHA_TEXT_LIMIT",
    "EMPTY_SHELL_TEXT_LIMIT",
    "LOGIN_FORM_HINTS",
    "LOGIN_TEXT_LIMIT",
    "PAGE_FAILURES",
    "PREVIEW_KEYWORDS",
    "PREVIEW_TEXT_LIMIT",
    "TOO_SHORT_TEXT_LIMIT",
    "PageVerdict",
    "classify_page",
]

# ---------------------------------------------------------------------------
# 阈值与关键词（集中在此，可调优）
# ---------------------------------------------------------------------------

#: 验证码判定：页面可见文本上限（超过则视为有真正文，不再怀疑验证码）
CAPTCHA_TEXT_LIMIT = 600
CAPTCHA_KEYWORDS: tuple[str, ...] = (
    "验证码",
    "captcha",
    "recaptcha",
    "hcaptcha",
    "turnstile",
    "verify you are human",
    "verify your identity",
    "verify you're not a robot",
    "human verification",
    "verification required",
    "i'm not a robot",
    "滑动验证",
    "环境异常",
    "访问异常",
    "安全验证",
)

#: 登录墙判定：页面可见文本上限
LOGIN_TEXT_LIMIT = 800
#: 登录墙表单特征提示（匹配表单 action/id/class/name 的独立词边界，避免 author 误命中 auth）
LOGIN_FORM_HINTS: tuple[str, ...] = ("login", "passport", "signin", "sign-in", "log-in", "auth")
_LOGIN_HINT_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:" + "|".join(re.escape(h) for h in LOGIN_FORM_HINTS) + r")(?:$|[^a-z0-9])"
)

#: 预览页判定：页面可见文本上限
PREVIEW_TEXT_LIMIT = 800
PREVIEW_KEYWORDS: tuple[str, ...] = (
    "试读",
    "仅限预览",
    "预览模式",
    "订阅预览",
    "会员预览",
    "开通会员",
    "立即订阅",
    "付费订阅",
    "订阅后",
    "购买完整",
    "解锁全文",
    "登录后查看全文",
)

#: 空壳判定：可见文本上限（低于且无结构元素 → JS 渲染需求）
EMPTY_SHELL_TEXT_LIMIT = 120

#: 正文过短判定：可见文本下限
TOO_SHORT_TEXT_LIMIT = 50

#: 全部失败类别（ok=False 时 failure 取值范围）
PAGE_FAILURES: frozenset[str] = frozenset(
    {"captcha_page", "login_wall", "preview_page", "empty_shell", "too_short"}
)

#: 可计为「有内容的结构元素」的标签（空壳判定用；img/video/iframe 需带 src）
_STRUCTURAL_TAGS = frozenset(
    {
        "p", "pre", "blockquote", "ul", "ol", "table", "article", "section",
        "main", "figure", "h1", "h2", "h3", "h4", "h5", "h6",
    }
)
_STRUCTURAL_MEDIA_TAGS = frozenset({"img", "video", "iframe"})

#: 空壳判定中视为站点壳（非正文）的语义容器
_CHROME_TAGS = frozenset({"header", "nav", "footer", "aside"})

#: 文本抽取前剔除的标签（脚本/样式内容不是「可见文本」）
_NONVISIBLE_TAGS = ("script", "style", "noscript", "template", "head")


@dataclass(frozen=True, slots=True)
class PageVerdict:
    """classify_page 的判定结果。ok=True 时 failure 为 None。"""

    ok: bool
    failure: str | None

    @classmethod
    def _pass(cls) -> PageVerdict:
        return cls(ok=True, failure=None)

    @classmethod
    def _fail(cls, failure: str) -> PageVerdict:
        return cls(ok=False, failure=failure)


def _clean_tree(html: str):
    """解析并返回剔除 script/style 等非可见标签后的树（深拷贝，不改入参）。"""
    root = lxml.html.fromstring(html)
    tree = copy.deepcopy(root)
    # 先快照再删子树，防止迭代期间 drop_tree() 跳掉后续节点（如 <noscript><style>）。
    for bad in list(tree.iter(_NONVISIBLE_TAGS)):
        if bad.getparent() is not None:
            bad.drop_tree()
    return tree


def _visible_text(tree) -> str:
    """可见文本：body 语义（文档树本身）的 text_content，空白折叠。"""
    text = tree.text_content() or ""
    return " ".join(text.split())


def _in_chrome(el) -> bool:
    parent = el.getparent()
    while parent is not None:
        if isinstance(parent.tag, str) and parent.tag.lower() in _CHROME_TAGS:
            return True
        parent = parent.getparent()
    return False


def _has_structural_content(tree) -> bool:
    """是否存在位于站点导航壳（header/nav/footer/aside）之外的结构内容。"""
    for el in tree.iter():
        if not isinstance(el.tag, str):
            continue
        tag = el.tag.lower()
        if tag in _CHROME_TAGS or _in_chrome(el):
            continue
        if tag in _STRUCTURAL_TAGS and (el.text_content() or "").strip():
            return True
        if tag in _STRUCTURAL_MEDIA_TAGS and (el.get("src") or "").strip():
            return True
    return False


def _has_login_form_feature(tree) -> bool:
    """登录表单特征：password 输入框，或表单标识含 login/passport/signin 提示。"""
    for el in tree.iter("input"):
        if (el.get("type") or "").lower() == "password":
            return True
    for form in tree.iter("form"):
        for attr in ("action", "id", "class", "name"):
            value = (form.get(attr) or "").lower()
            if value and _LOGIN_HINT_RE.search(value):
                return True
    return False


def classify_page(html: str, url: str) -> PageVerdict:
    """判定一个 200 响应是不是真正文（HTTP 200 ≠ 正文，铁律 6）。

    判定顺序即优先级：captcha → login_wall → preview_page → empty_shell
    → too_short。验证码最先（绝不放过）；登录墙/预览页次之（都需要
    表单/关键词特征 + 文本量低于阈值，正常长文不受影响）；空壳在
    too_short 之前（带结构的短页更可能是渲染问题而非内容问题）。

    :param html: 原始响应 HTML（不是 readability 输出）
    :param url: 页面 URL（仅作诊断语境；判定本身与 URL 无关）
    :return: PageVerdict；ok=False 时 failure ∈ PAGE_FAILURES
    """
    try:
        tree = _clean_tree(html)
    except (lxml.etree.LxmlError, ValueError):
        # 无法解析的响应体不可能是正文：按空壳处理（走 needs_client 旁路人工看）
        return PageVerdict._fail("empty_shell")

    text = _visible_text(tree)
    lowered = text.lower()
    text_len = len(text)
    has_form = next(tree.iter("form"), None) is not None

    if (
        has_form
        and text_len < CAPTCHA_TEXT_LIMIT
        and any(kw in lowered for kw in CAPTCHA_KEYWORDS)
    ):
        return PageVerdict._fail("captcha_page")

    if has_form and _has_login_form_feature(tree) and text_len < LOGIN_TEXT_LIMIT:
        return PageVerdict._fail("login_wall")

    if text_len < PREVIEW_TEXT_LIMIT and any(kw in text for kw in PREVIEW_KEYWORDS):
        return PageVerdict._fail("preview_page")

    if text_len < EMPTY_SHELL_TEXT_LIMIT and not _has_structural_content(tree):
        return PageVerdict._fail("empty_shell")

    if text_len < TOO_SHORT_TEXT_LIMIT:
        return PageVerdict._fail("too_short")

    return PageVerdict._pass()
