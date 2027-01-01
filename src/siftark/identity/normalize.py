"""通用 URL 清洗工具（§3.6「通用网页」行规则表 + 各平台解析器复用）。

保守原则：**不确定是否影响内容身份的参数一律保留**。追踪参数清单刻意
很短——只收「确定无身份意义」的：utm_* 前缀 + 少数常见分享/来源追踪
参数。宁可多留一个垃圾参数，不可误删一个身份参数；名单外的参数
（如 p、sn、__biz、mid、idx、v、list、bvid）永远不会被本模块剥掉。

口径说明（两种并存是设计使然，不是不一致）：
- ``keep_order=True``（默认）：参数保持原始顺序——身份解析（parsers 的
  web 分支）用这个口径，保序更贴近内容身份，两次同序提交得到逐字符
  相同的 native_id。
- ``keep_order=False``：参数按 (name, value) 排序——仅用于展示/日志的
  稳定形式（``canonical_url_for_display``），不参与身份。
"""

from __future__ import annotations

from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

__all__ = [
    "TRACKING_PARAMS",
    "canonical_path",
    "canonical_url_for_display",
    "is_tracking_param",
    "remove_fragment",
    "strip_tracking_params",
]

#: 保守追踪参数清单：只列确定无身份意义的（utm_* 前缀另行判断）。
#: b 站spm/分享系参数、微信 from 分享来源，均为来源追踪，不影响内容身份。
TRACKING_PARAMS: frozenset[str] = frozenset(
    {
        "share_source",
        "share_medium",
        "from",
        "spmid",
        "from_spmid",
        "spm_id_from",
        "vd_source",
        "seid",
        "xsec_token",
        "fbclid",
        "gclid",
    }
)


def is_tracking_param(name: str) -> bool:
    """该查询参数是否确定无身份意义（utm_* 前缀或保守清单命中）。"""
    cur = name
    for _ in range(3):
        lowered = cur.strip().lower()
        if lowered.startswith("utm_") or lowered in TRACKING_PARAMS:
            return True
        decoded = unquote(cur)
        if decoded == cur:
            break
        cur = decoded
    return False


def remove_fragment(url: str) -> str:
    """去掉 URL 的 hash 片段（# 及其后内容），其余逐字保留。"""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))


def strip_tracking_params(url: str, *, keep_order: bool = True) -> str:
    """去 hash + 剥追踪参数（保守清单）；其余参数与路径逐字保留。

    keep_order=True 按原始顺序保留（身份口径）；False 按 (name, value)
    排序（展示/日志口径）。空值参数（``?a=``）原样保留，不静默丢弃。
    """
    parts = urlsplit(url)
    kept = [
        (name, value)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
        if not is_tracking_param(name)
    ]
    if not keep_order:
        kept = sorted(kept)
    query = urlencode(kept) if kept else ""
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def canonical_url_for_display(url: str) -> str:
    """展示/日志用的稳定形式：去 hash + 剥追踪参数 + 参数排序。

    仅用于输出给人看或写日志；身份解析一律走保序口径（见模块 docstring）。
    """
    return strip_tracking_params(url, keep_order=False)


#: 路径段内保持字面的字符集（RFC 3986 pchar 子集：段内合法且无编码歧义，
#: 含维基括号/冒号/逗号等常见字面）。其余字符（空格、非 ASCII、``%`` 等）
#: 一律补码；``/`` 不在此列——它只作段分隔，永不被补进段内。
_PATH_SEGMENT_SAFE = ":@!$&'()*+,;="


def _canonical_segment(segment: str) -> str:
    """单个路径段的编码归一：先解码再按固定 safe 集重编码。

    ``%2f`` 与 ``%2F`` 统一为大写；未编码非 ASCII（如 ``文章``）补码；
    已规范段逐字稳定（幂等）。解码保证 ``%2F`` 不会被误当段分隔展开。
    """
    return quote(unquote(segment), safe=_PATH_SEGMENT_SAFE)


def canonical_path(path: str) -> str:
    """路径规范化（身份口径）：空段折叠 + 逐段编码归一。

    空段折叠一并覆盖「重复斜杠归一」与「尾斜杠规则」（路径非空且非 "/"
    时去尾斜杠；根路径恒 "/"）。``/docs/``→``/docs``、``//a///b``→``/a/b``、
    ``/``→``/``。R03-T03 起 web 身份与路由 fragment 路径共用本函数。
    """
    segments = [_canonical_segment(segment) for segment in path.split("/") if segment]
    return "/" + "/".join(segments) if segments else "/"
