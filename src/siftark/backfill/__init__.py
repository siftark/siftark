"""回填登记器（任务卡 P1-T8）：既有 web-clips 文章只登记、不移动。

把 ``<library_root>/articles/`` 的既有文章登记为 ``metadata_only`` +
``source_text`` capture（标题与正文段落落 documents 表，G1-4 LIKE 可
命中）；对库根文件只读现算哈希，绝不写/改/移/删。真实回填执行发生在
阶段出口门禁；本包交付登记器代码 + 离线单测。
"""

from siftark.backfill.parse import (
    STRUCTURAL_SECTIONS,
    ArticleMeta,
    ParseFailure,
    parse_article,
)
from siftark.backfill.register import (
    ADAPTER,
    ADAPTER_REVISION,
    COVERAGE_MODE,
    BackfillReport,
    RegisteredArticle,
    backfill_articles,
)

__all__ = [
    "ADAPTER",
    "ADAPTER_REVISION",
    "COVERAGE_MODE",
    "STRUCTURAL_SECTIONS",
    "ArticleMeta",
    "BackfillReport",
    "ParseFailure",
    "RegisteredArticle",
    "backfill_articles",
    "parse_article",
]
