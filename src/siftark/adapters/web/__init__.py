"""通用网页文章适配器（任务卡 P1-T7）：抓取梯度第一级「直接 HTTP」。

五个子模块串成端到端管道：fetch（HTTP 抓取 + 网络闸门）→ validate
（HTTP 200 ≠ 正文校验）→ extract（readability 正文 + 自写 Markdown 转换）
→ images（正文图片本地化，失败降级不中断）→ pipeline（编排：状态机
推进 + 资料包落盘 + catalog 登记）。

JS 渲染页（empty_shell 判定）不在本包处理——落 needs_client，走
P1-T10 无头 Chrome 快照管道；无头浏览器**不在本卡范围**。
"""

from siftark.adapters.capture import CaptureOutcome
from siftark.adapters.web.extract import ExtractedArticle, extract_article
from siftark.adapters.web.fetch import (
    FETCH_ERROR_CATEGORIES,
    FetchedPage,
    FetchError,
    fetch_page,
)
from siftark.adapters.web.images import ImageOutcome, localize_images
from siftark.adapters.web.pipeline import ADAPTER_NAME, capture_web_page
from siftark.adapters.web.validate import PAGE_FAILURES, PageVerdict, classify_page

__all__ = [
    "ADAPTER_NAME",
    "CaptureOutcome",
    "ExtractedArticle",
    "FETCH_ERROR_CATEGORIES",
    "FetchError",
    "FetchedPage",
    "ImageOutcome",
    "PAGE_FAILURES",
    "PageVerdict",
    "capture_web_page",
    "classify_page",
    "extract_article",
    "fetch_page",
    "localize_images",
]
