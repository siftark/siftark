"""URL 身份解析（§3.6）：submitted_url → canonical_identity + resolved_page_url。

消费方：P1-T5（幂等提交——用 CanonicalIdentity.dedup_key() 对齐
catalog.resources 的 UNIQUE 三元组）、P1-T7 与 P2 平台适配器（注入真实
短链展开器）。temporary_media_url 不在本包职责内（P2）。

R02-T02 起 files 子模块提供文件直链联合分类（后缀 ∪ MIME），
供 HTTP 与 JS 渲染梯度共用文件闸门。

R03-T03 起 routes 子模块提供 hash 片段路由判定：路由 fragment
（``#/path`` 等，含路径段分隔）参与 web 身份去重，普通章节锚点归并；
UrlIdentity 增补 route_basis（判定依据）与 needs_review（advisory
待复核位——旧键合并建议见 routes.legacy_merged_identity）。
"""

from siftark.identity.files import (
    FILE_SUFFIX_CATEGORIES,
    FileClassification,
    classify_file_link,
    is_file_link_url,
)
from siftark.identity.normalize import (
    TRACKING_PARAMS,
    canonical_path,
    canonical_url_for_display,
    is_tracking_param,
    remove_fragment,
    strip_tracking_params,
)
from siftark.identity.parsers import (
    SHORT_LINK_HOSTS,
    IdentityError,
    ShortLinkUnresolved,
    detect_platform,
    extract_first_url,
    parse,
)
from siftark.identity.routes import (
    classify_fragment,
    legacy_merged_identity,
    normalize_route_fragment,
)
from siftark.identity.types import (
    PLATFORMS,
    ROUTE_BASES,
    ROUTE_FRAGMENT,
    CanonicalIdentity,
    UrlIdentity,
)

__all__ = [
    "PLATFORMS",
    "ROUTE_BASES",
    "ROUTE_FRAGMENT",
    "SHORT_LINK_HOSTS",
    "CanonicalIdentity",
    "FILE_SUFFIX_CATEGORIES",
    "FileClassification",
    "IdentityError",
    "ShortLinkUnresolved",
    "TRACKING_PARAMS",
    "UrlIdentity",
    "canonical_path",
    "canonical_url_for_display",
    "classify_file_link",
    "classify_fragment",
    "detect_platform",
    "extract_first_url",
    "is_file_link_url",
    "is_tracking_param",
    "legacy_merged_identity",
    "normalize_route_fragment",
    "parse",
    "remove_fragment",
    "strip_tracking_params",
]
