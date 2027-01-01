"""关键词检索引擎（任务卡 P3-2）：通道程序化判定 + trigram FTS + LIKE 回退。

- :class:`KeywordHit` / :class:`KeywordOutcome`：引擎返回结构；
- :func:`search_keyword`：主入口（conn 直查，CLI/MCP/测试均可直接用）；
- :func:`explain_channel`：给人看的通道判定说明（CLI debug 用）。

设计依据：核验报告 §10 实验结论——trigram 对 ≥3 字连续子串可命中，
两字词（如「微信」）MATCH 静默 0 行，因此回退必须**程序化判定**，
不依赖调用方记得（见 :func:`_pick_channel`）。
"""

from siftark.search.keyword import (
    LIKE_CHANNEL_SCORE,
    MAX_HITS_PER_RESOURCE,
    MAX_QUERY_CHARS,
    MAX_TOTAL_HITS,
    METADATA_CHANNEL_SCORE,
    SEARCH_FILTER_KEYS,
    SNIPPET_MAX_CHARS,
    KeywordHit,
    KeywordOutcome,
    explain_channel,
    search_keyword,
)

__all__ = [
    "LIKE_CHANNEL_SCORE",
    "MAX_HITS_PER_RESOURCE",
    "MAX_QUERY_CHARS",
    "MAX_TOTAL_HITS",
    "METADATA_CHANNEL_SCORE",
    "SEARCH_FILTER_KEYS",
    "SNIPPET_MAX_CHARS",
    "KeywordHit",
    "KeywordOutcome",
    "explain_channel",
    "search_keyword",
]
