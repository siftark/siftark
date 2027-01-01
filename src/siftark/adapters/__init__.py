"""内容适配器：把某个平台/形态的链接变成资料包（P1-T7 起）。

本包是编排层：消费 policy（闸门）/ identity（身份）/ jobs（状态机）/
objects（资料包）/ catalog（登记）五个既有模块，产出 §3.1 资料包与
catalog 行。每个平台/形态一个子包；本卡只实现 ``web``（通用网页文章）。
"""

from siftark.adapters.capture import CaptureOutcome
from siftark.adapters.web import (
    ExtractedArticle,
    FetchedPage,
    FetchError,
    ImageOutcome,
    PageVerdict,
    capture_web_page,
    classify_page,
    extract_article,
    fetch_page,
    localize_images,
)

__all__ = [
    "CaptureOutcome",
    "ExtractedArticle",
    "FetchError",
    "FetchedPage",
    "ImageOutcome",
    "PageVerdict",
    "capture_web_page",
    "classify_page",
    "extract_article",
    "fetch_page",
    "localize_images",
]
